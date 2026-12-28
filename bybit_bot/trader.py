"""Voert orders uit en bewaakt de risicolimieten. Het AI-model kan hier niet omheen."""

import logging
import math
import time
import uuid
from datetime import datetime, timezone

from .exchange import TAKER_FEE, Fill, OrderRejected, OrderUncertain

log = logging.getLogger("bybit_bot")
FORGET_UNKNOWN_ORDER_AFTER = 300  # seconden


class TradeRefused(Exception):
    pass


class Trader:
    def __init__(self, config, exchange, ledger):
        self.config, self.risk = config, config.risk
        self.exchange, self.ledger = exchange, ledger
        self.trades_left = 0

    def start_cycle(self):
        self.trades_left = self.risk.max_trades_per_cycle

    def bids(self):
        return {s: self.exchange.quotes(s)[0] for s in self.config.symbols}

    def buy_block(self, equity):
        """Reden waarom nieuwe aankopen geblokkeerd zijn, of None."""
        self.ledger.start_day(datetime.now(timezone.utc).date().isoformat(), equity)
        day_start = self.ledger.data["day_start_equity"]
        if equity <= day_start * (1 - self.risk.max_daily_loss_pct / 100):
            return "dagverlieslimiet bereikt"
        if equity <= self.ledger.data["budget"] * (1 - self.risk.max_drawdown_pct / 100):
            return "maximale totale verlieslimiet bereikt"
        return None

    def buy(self, symbol, quote_amount, reason=""):
        self._check(symbol, quote_amount)
        bids = self.bids()
        equity = self.ledger.equity(bids)
        blocked = self.buy_block(equity)
        if blocked:
            raise TradeRefused(blocked)

        held = self.ledger.amount(symbol) * bids[symbol]
        room = min(
            equity * self.risk.max_order_pct / 100,
            equity * self.risk.max_position_pct / 100 - held,
            equity * self.risk.max_total_exposure_pct / 100 - (equity - self.ledger.cash),
            self.ledger.cash * 0.995,  # marge voor kosten en slippage
        )
        if quote_amount > room:
            raise TradeRefused(f"maximaal {max(room, 0):.2f} {self.config.quote} toegestaan voor {symbol}")

        ask = self.exchange.quotes(symbol)[1]
        amount = self.exchange.round_amount(symbol, quote_amount / ask, ask)
        return self._execute(symbol, "buy", amount, ask, reason)

    def sell(self, symbol, percent, reason=""):
        self._check(symbol, percent)
        if percent > 100:
            raise TradeRefused("percent mag niet boven 100 liggen")
        return self._sell(symbol, percent, reason)

    def _sell(self, symbol, percent, reason):
        held = self.ledger.amount(symbol)
        if not held:
            raise TradeRefused(f"geen positie in {symbol}")
        bid = self.exchange.quotes(symbol)[0]
        amount = self.exchange.round_amount(symbol, held * percent / 100, bid)
        return self._execute(symbol, "sell", amount, bid, reason)

    def _check(self, symbol, value):
        if symbol not in self.config.symbols:
            raise TradeRefused(f"{symbol} is niet toegestaan; kies uit {self.config.symbols}")
        if not math.isfinite(value) or value <= 0:
            raise TradeRefused("waarde moet groter dan 0 zijn")
        if self.trades_left <= 0:
            raise TradeRefused("maximaal aantal transacties voor deze ronde bereikt")

    def _execute(self, symbol, side, amount, price, reason):
        if self.ledger.pending:
            raise TradeRefused("een eerdere order is nog niet bevestigd")
        if amount <= 0:
            raise TradeRefused("bedrag is lager dan het minimum van Bybit")
        self.trades_left -= 1

        if self.config.mode == "paper":
            value = amount * price
            fill = (Fill(amount * (1 - TAKER_FEE), value) if side == "buy"
                    else Fill(amount, value * (1 - TAKER_FEE)))
        else:
            # Eerst vastleggen, dan versturen: na een crash is de order terug te vinden.
            link_id = f"aibot-{uuid.uuid4().hex[:24]}"
            self.ledger.set_pending(
                {"symbol": symbol, "side": side, "link_id": link_id, "reason": reason, "time": time.time()}
            )
            try:
                self.exchange.submit(symbol, side, amount, link_id)
            except OrderRejected as error:
                self.ledger.set_pending(None)
                raise TradeRefused(f"Bybit weigerde de order: {error}") from error
            except OrderUncertain as error:
                log.warning("Antwoord op order %s onzeker: %s", link_id, error)
            try:
                fill = self.exchange.wait_for_fill(symbol, side, link_id)
            except OrderUncertain as error:
                raise TradeRefused(f"order verstuurd maar nog niet bevestigd: {error}") from error

        self.ledger.apply(symbol, side, fill, reason)
        if fill.base <= 0:
            raise TradeRefused("order is niet uitgevoerd")
        log.info("%s %s: %.8f voor %.2f %s (%s)", side.upper(), symbol, fill.base, fill.quote,
                 self.config.quote, reason)
        return fill

    def resolve_pending(self):
        """Zoek een onbevestigde order op. True als er niets meer openstaat."""
        pending = self.ledger.pending
        if not pending:
            return True
        try:
            fill = self.exchange.find_fill(pending["symbol"], pending["side"], pending["link_id"])
        except OrderUncertain as error:
            log.warning("Order %s nog onzeker: %s", pending["link_id"], error)
            return False
        if fill is None:
            if time.time() - pending["time"] < FORGET_UNKNOWN_ORDER_AFTER:
                return False
            log.warning("Order %s is bij Bybit onbekend en vervalt", pending["link_id"])
            self.ledger.set_pending(None)
        else:
            self.ledger.apply(pending["symbol"], pending["side"], fill, pending["reason"])
            log.info("Order %s alsnog verwerkt", pending["link_id"])
        return True

    def check_stops(self):
        """Verkoop posities die door de stop-loss zakken. Werkt ook zonder AI-model."""
        if not self.resolve_pending():
            return
        for symbol in list(self.ledger.data["positions"]):
            try:
                bid = self.exchange.quotes(symbol)[0]
                if bid <= self.ledger.entry_price(symbol) * (1 - self.risk.stop_loss_pct / 100):
                    if self.exchange.round_amount(symbol, self.ledger.amount(symbol), bid):
                        self._sell(symbol, 100, "stop-loss")
            except Exception as error:  # één munt mag de andere stops niet blokkeren
                log.error("Stop-loss voor %s mislukt: %s", symbol, error)
