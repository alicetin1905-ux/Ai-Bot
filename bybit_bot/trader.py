"""Voert orders uit en bewaakt de risicolimieten. Het AI-model kan hier niet omheen."""

import logging
import math
import time
import uuid
from datetime import datetime, timezone

from .config import MAINTENANCE_MARGIN
from .exchange import PERP_TAKER_FEE, TAKER_FEE, Fill, OrderRejected, OrderUncertain

log = logging.getLogger("bybit_bot")
MAX_TARGETS = 3
FORGET_UNKNOWN_ORDER_AFTER = 300  # seconden
# Aanname voor paper trading: 0,01% van de positie per 8 uur. Werkelijke tarieven wisselen.
FUNDING_PER_SECOND = 0.0001 / (8 * 3600)


class TradeRefused(Exception):
    pass


class Trader:
    def __init__(self, config, exchange, ledger):
        self.config, self.risk = config, config.risk
        self.exchange, self.ledger = exchange, ledger
        self.trades_left = 0
        self.fee = PERP_TAKER_FEE if config.leverage > 1 else TAKER_FEE

    def start_cycle(self):
        self.trades_left = self.risk.max_trades_per_cycle

    def bids(self):
        return {s: self.exchange.quotes(s)[0] for s in self.config.symbols}

    def liquidation_price(self, symbol):
        """Prijs waarop een hefboompositie wordt geliquideerd, of None."""
        entry = self.ledger.entry_price(symbol)
        if self.config.leverage <= 1 or not entry:
            return None
        distance = 1 / self.config.leverage - MAINTENANCE_MARGIN
        return entry * (1 + distance if self.ledger.amount(symbol) < 0 else 1 - distance)

    def exposure(self, bids):
        """Totale positiewaarde; long en short tellen allebei volledig mee."""
        return sum(abs(self.ledger.amount(s)) * bids[s] for s in self.config.symbols)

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
        return self._open(symbol, "buy", quote_amount, reason)

    def short(self, symbol, quote_amount, reason=""):
        if self.config.leverage <= 1:
            raise TradeRefused("short kan niet op spot")
        return self._open(symbol, "short", quote_amount, reason)

    def _open(self, symbol, side, quote_amount, reason):
        self._check(symbol, quote_amount)
        if self.ledger.amount(symbol) * (1 if side == "buy" else -1) < 0:
            raise TradeRefused(f"sluit eerst de bestaande positie in {symbol}")
        bids = self.bids()
        equity = self.ledger.equity(bids)
        blocked = self.buy_block(equity)
        if blocked:
            raise TradeRefused(blocked)

        held = abs(self.ledger.amount(symbol)) * bids[symbol]
        # Bij spot is de ruimte gelijk aan de cash. Met hefboom telt de positiewaarde, niet de marge.
        exposure = self.exposure(bids)
        room = min(
            equity * self.risk.max_order_pct / 100,
            equity * self.risk.max_position_pct / 100 - held,
            equity * self.risk.max_total_exposure_pct / 100 - exposure,
            (equity * self.config.leverage - exposure) * 0.995,  # marge voor kosten en slippage
        )
        if quote_amount > room:
            raise TradeRefused(f"maximaal {max(room, 0):.2f} {self.config.quote} toegestaan voor {symbol}")

        bid, ask = self.exchange.quotes(symbol)
        price = ask if side == "buy" else bid
        amount = self.exchange.round_amount(symbol, quote_amount / price, price)
        return self._execute(symbol, side, amount, price, reason)

    def sell(self, symbol, percent, reason=""):
        """Verklein een long."""
        self._check(symbol, percent)
        if self.ledger.amount(symbol) <= 0:
            raise TradeRefused(f"geen longpositie in {symbol}")
        return self._close(symbol, percent, reason)

    def cover(self, symbol, percent, reason=""):
        """Verklein een short."""
        self._check(symbol, percent)
        if self.ledger.amount(symbol) >= 0:
            raise TradeRefused(f"geen shortpositie in {symbol}")
        return self._close(symbol, percent, reason)

    def _close(self, symbol, percent, reason):
        if percent > 100:
            raise TradeRefused("percent mag niet boven 100 liggen")
        held = self.ledger.amount(symbol)
        bid, ask = self.exchange.quotes(symbol)
        side, price = ("sell", bid) if held > 0 else ("cover", ask)
        amount = self.exchange.round_amount(symbol, abs(held) * percent / 100, price)
        if amount and percent == 100 and self.config.leverage > 1:
            amount = abs(held)  # geen restje dat een positie de andere kant op blokkeert
        return self._execute(symbol, side, amount, price, reason)

    def set_exits(self, symbol, stop_loss_pct, take_profits, trailing_pct=0, trailing_start_pct=0):
        """Leg het exitplan van een open positie vast. De bot voert het tussen de beslisrondes uit.

        Alle percentages zijn koersbeweging. take_profits is een lijst met at_pct (winst waarbij
        gesloten wordt) en close_pct (deel van de dan resterende positie). trailing_pct 0 is uit.
        """
        if not self.ledger.amount(symbol):
            raise TradeRefused(f"geen positie in {symbol}")
        targets = sorted(([t["at_pct"], t["close_pct"]] for t in take_profits), key=lambda t: t[0])
        values = [stop_loss_pct, trailing_pct, trailing_start_pct, *(v for t in targets for v in t)]
        if not all(math.isfinite(v) for v in values):
            raise TradeRefused("ongeldig getal in exitplan")
        if not 0 < stop_loss_pct <= self.risk.stop_loss_pct:
            raise TradeRefused(f"stop-loss moet tussen 0 en {self.risk.stop_loss_pct:g}% liggen")
        if len(targets) > MAX_TARGETS or any(not (0 < at <= 100 and 0 < part <= 100) for at, part in targets):
            raise TradeRefused(f"maximaal {MAX_TARGETS} take-profits, elk tussen 0 en 100%")
        if not (0 <= trailing_pct < 100 and 0 <= trailing_start_pct <= 100):
            raise TradeRefused("trailing stop moet tussen 0 en 100% liggen")
        if not targets and not trailing_pct:
            targets = [[self.risk.take_profit_pct, 100]]
        position = self.ledger.data["positions"][symbol]
        if not trailing_pct:
            position.pop("best", None)  # anders blijft de beste koers staan: een trail zakt nooit terug
        position["exits"] = {"stop": stop_loss_pct, "targets": targets,
                             "trailing": trailing_pct, "trailing_start": trailing_start_pct}
        self.ledger.save()

    def exits(self, symbol):
        """Het geldende exitplan, of de standaardwaarden uit config.json."""
        return self.ledger.data["positions"][symbol].setdefault("exits", {
            "stop": self.risk.stop_loss_pct, "targets": [[self.risk.take_profit_pct, 100]],
            "trailing": 0, "trailing_start": 0})

    def exit_prices(self, symbol):
        """Het exitplan omgerekend naar koersen, of None zonder positie."""
        if not self.ledger.amount(symbol):
            return None
        plan, entry = self.exits(symbol), self.ledger.entry_price(symbol)
        direction = 1 if self.ledger.amount(symbol) > 0 else -1
        best = self.ledger.data["positions"][symbol].get("best")
        return {
            "stop": entry * (1 - direction * plan["stop"] / 100),
            "targets": [{"price": entry * (1 + direction * at / 100), "close_pct": part}
                        for at, part in plan["targets"]],
            "trailing_pct": plan["trailing"],
            "trailing_start": entry * (1 + direction * plan["trailing_start"] / 100),
            "trailing_stop": best * (1 - direction * plan["trailing"] / 100) if best and plan["trailing"] else None,
        }

    def _update_trailing(self, symbol, price, direction, gain):
        """Schuif de beste koers op zodra de trailing stop actief is."""
        plan, position = self.exits(symbol), self.ledger.data["positions"][symbol]
        best = position.get("best")
        if plan["trailing"] and (gain >= plan["trailing_start"] if best is None else (price - best) * direction > 0):
            position["best"] = price
            self.ledger.save()

    def _run_exits(self, symbol, price, direction):
        gain = (price / self.ledger.entry_price(symbol) - 1) * direction * 100
        self._update_trailing(symbol, price, direction, gain)
        prices = self.exit_prices(symbol)
        trailing = prices["trailing_stop"]
        reason = ("stop-loss" if (prices["stop"] - price) * direction >= 0
                  else "trailing stop" if trailing and (trailing - price) * direction >= 0 else None)
        if reason:
            if self.exchange.round_amount(symbol, abs(self.ledger.amount(symbol)), price):
                self._close(symbol, 100, reason)
            return
        targets = self.exits(symbol)["targets"]
        while targets and gain >= targets[0][0]:
            # Eerst van de lijst: de order slaat beide wijzigingen in één keer op.
            target = targets.pop(0)
            if not self.exchange.round_amount(symbol, abs(self.ledger.amount(symbol)) * target[1] / 100, price):
                self.ledger.save()  # deel is te klein om te verhandelen
                continue
            try:
                self._close(symbol, target[1], "take-profit")
            except Exception:
                if not self.ledger.pending:
                    targets.insert(0, target)
                    self.ledger.save()
                raise
            if not self.ledger.amount(symbol):
                return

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
            if side in ("sell", "short"):
                fill = Fill(amount, value * (1 - self.fee))
            elif self.config.leverage > 1:
                fill = Fill(amount, value * (1 + self.fee))
            else:  # bij spot gaan de kosten van de ontvangen munten af
                fill = Fill(amount * (1 - self.fee), value)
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

    def _charge_funding(self):
        # Longs betalen; dat shorts meestal ontvangen, telt voorzichtigheidshalve niet mee.
        notional = sum(max(0, p["cost"]) for p in self.ledger.data["positions"].values())
        self.ledger.charge_funding(time.time(), notional * FUNDING_PER_SECOND)

    def _liquidate(self, symbol):
        """Simuleer liquidatie: de volledige marge van deze positie is weg."""
        amount = self.ledger.amount(symbol)
        cost = abs(amount) * self.ledger.entry_price(symbol)
        side, sign = ("sell", -1) if amount > 0 else ("cover", 1)
        self.ledger.apply(symbol, side, Fill(abs(amount), cost * (1 + sign / self.config.leverage)), "liquidatie")
        log.warning("LIQUIDATIE %s: marge van %.2f %s verloren", symbol,
                    cost / self.config.leverage, self.config.quote)

    def check_stops(self):
        """Voer liquidaties en exitplannen uit. Werkt ook zonder AI-model."""
        if not self.resolve_pending():
            return
        if self.config.leverage > 1:
            self._charge_funding()
        for symbol in list(self.ledger.data["positions"]):
            try:
                held = self.ledger.amount(symbol)
                direction = 1 if held > 0 else -1
                price = self.exchange.quotes(symbol)[0 if held > 0 else 1]
                liquidation = self.liquidation_price(symbol)
                if liquidation and (liquidation - price) * direction >= 0:
                    self._liquidate(symbol)
                    continue
                self._run_exits(symbol, price, direction)
            except Exception as error:  # één munt mag de andere stops niet blokkeren
                log.error("Controle stop-loss/take-profit voor %s mislukt: %s", symbol, error)
