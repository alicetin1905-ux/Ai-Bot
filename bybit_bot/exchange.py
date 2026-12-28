"""Bybit spot via ccxt. Marktdata is publiek; orders vereisen API-keys."""

import time
from dataclasses import dataclass

import ccxt

from .config import REGIONS

FINAL_STATUSES = {"Filled", "Cancelled", "PartiallyFilledCanceled", "Rejected", "Deactivated"}
TAKER_FEE = 0.001  # aannames voor paper trading
PERP_TAKER_FEE = 0.00055


class OrderRejected(Exception):
    """De beurs heeft de order zeker niet uitgevoerd."""


class OrderUncertain(Exception):
    """Onbekend of de order is uitgevoerd; eerst uitzoeken, niet opnieuw sturen."""


@dataclass(frozen=True)
class Fill:
    base: float  # netto ontvangen (koop) of verkochte (verkoop) hoeveelheid munten
    quote: float  # netto betaald (koop) of ontvangen (verkoop) bedrag


class BybitSpot:
    def __init__(self, config, api_key="", api_secret=""):
        self.symbols = config.symbols
        perpetual = config.leverage > 1 and config.region != "kraken"
        options = {"defaultType": "swap" if perpetual else "spot",
                   "fetchMarkets": {"types": ["linear" if perpetual else "spot"]}}
        params = {"enableRateLimit": True, "timeout": 15000, "options": options}
        if config.mode != "paper":
            params |= {"apiKey": api_key, "secret": api_secret}
        self.client = getattr(ccxt, REGIONS[config.region])(params)
        if config.mode == "demo":
            self.client.enable_demo_trading(True)

    def connect(self):
        markets = self.client.load_markets()
        missing = [s for s in self.symbols if s not in markets or markets[s].get("active") is False]
        if missing:
            raise RuntimeError(f"Niet verhandelbaar op deze Bybit-omgeving: {missing}. Controleer region en quote.")

    def check_account(self):
        # Klassieke accounts lezen 'qty' bij een marktkoop als bedrag in plaats van munten.
        if not self.client.is_unified_enabled()[1]:
            raise RuntimeError("Dit account is geen Unified Trading Account; upgrade het eerst bij Bybit.")
        return self.client.fetch_balance()["free"]

    def quotes(self, symbol):
        ticker = self.client.fetch_ticker(symbol)
        bid, ask = ticker.get("bid") or ticker.get("last"), ticker.get("ask") or ticker.get("last")
        if not bid or not ask:
            raise RuntimeError(f"Geen prijs beschikbaar voor {symbol}")
        return float(bid), float(ask)

    def candles(self, symbol, timeframe, limit):
        return self.client.fetch_ohlcv(symbol, timeframe, limit=limit)

    def round_amount(self, symbol, amount, price):
        """Rond af op de stapgrootte; 0 als de order onder het minimum van Bybit valt."""
        try:
            amount = float(self.client.amount_to_precision(symbol, amount))
        except ccxt.InvalidOrder:
            return 0.0
        limits = self.client.market(symbol)["limits"]
        min_amount = limits["amount"].get("min") or 0
        min_cost = limits["cost"].get("min") or 0
        return amount if amount >= min_amount and amount * price >= min_cost else 0.0

    def submit(self, symbol, side, amount, link_id):
        try:
            self.client.create_order(
                symbol, "market", side, amount, params={"clientOrderId": link_id, "isLeverage": 0}
            )
        except ccxt.NetworkError as error:
            raise OrderUncertain(str(error)) from error
        except ccxt.BaseError as error:
            raise OrderRejected(str(error)) from error

    def find_fill(self, symbol, side, link_id):
        """Fill van een afgeronde order, None als Bybit de order niet kent.

        Een order die nog loopt of niet opvraagbaar is geeft OrderUncertain.
        """
        request = {"category": "spot", "symbol": self.client.market(symbol)["id"], "orderLinkId": link_id}
        try:
            for endpoint in (self.client.privateGetV5OrderRealtime, self.client.privateGetV5OrderHistory):
                rows = endpoint(request)["result"]["list"]
                if rows:
                    return self._parse_fill(symbol, side, rows[0])
        except ccxt.BaseError as error:
            raise OrderUncertain(str(error)) from error
        return None

    def wait_for_fill(self, symbol, side, link_id, attempts=8, delay=0.5):
        for _ in range(attempts):
            try:
                fill = self.find_fill(symbol, side, link_id)
                if fill is not None:
                    return fill
            except OrderUncertain:
                pass
            time.sleep(delay)
        raise OrderUncertain(f"order {link_id} nog niet bevestigd")

    def _parse_fill(self, symbol, side, row):
        if row["orderStatus"] not in FINAL_STATUSES:
            raise OrderUncertain(f"orderstatus {row['orderStatus']}")
        market = self.client.market(symbol)
        base, quote = float(row["cumExecQty"] or 0), float(row["cumExecValue"] or 0)
        fees = row.get("cumFeeDetail")
        if not fees:  # Bybit rekent spotkosten in de ontvangen munt
            received = market["base"] if side == "buy" else market["quote"]
            fees = {received: row.get("cumExecFee") or 0}
        base_fee, quote_fee = (float(fees.get(market[k], 0) or 0) for k in ("base", "quote"))
        if side == "buy":
            return Fill(base - base_fee, quote + quote_fee)
        return Fill(base + base_fee, quote - quote_fee)
