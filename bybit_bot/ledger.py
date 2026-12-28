"""Eigen boekhouding van de bot, op schijf.

Shorts hebben een negatieve hoeveelheid en een negatieve kostprijs. De waarde is
steeds cash plus hoeveelheid maal koers, voor long en short gelijk.

De bot kent alleen het toegewezen budget en wat hij zelf kocht. Munten die al op
je account stonden tellen niet mee en worden nooit verkocht.
"""

import json
import os
import time
from pathlib import Path

HISTORY_SECONDS = 1800
HISTORY_POINTS = 1488  # 31 dagen


class Ledger:
    def __init__(self, path, budget):
        self.path = Path(path)
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        else:
            self.data = {
                "budget": budget,
                "cash": budget,
                "positions": {},
                "pending": None,
                "day": None,
                "day_start_equity": budget,
                "trades": [],
            }
        self.data.setdefault("history", [])  # [tijd, waarde], voor het dashboard
        self.data.setdefault("decision", None)

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(self.data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.path)

    @property
    def cash(self):
        return self.data["cash"]

    @property
    def pending(self):
        return self.data["pending"]

    def amount(self, symbol):
        return self.data["positions"].get(symbol, {}).get("amount", 0.0)

    def entry_price(self, symbol):
        position = self.data["positions"].get(symbol)
        return position["cost"] / position["amount"] if position else None

    def equity(self, bids):
        return self.cash + sum(p["amount"] * bids[s] for s, p in self.data["positions"].items())

    def start_day(self, day, equity):
        if self.data["day"] != day:
            self.data.update(day=day, day_start_equity=equity)
            self.save()

    def record_equity(self, now, equity):
        history = self.data["history"]
        if not history or now - history[-1][0] >= HISTORY_SECONDS:
            history.append([now, equity])
            del history[:-HISTORY_POINTS]
            self.save()

    def set_decision(self, text):
        self.data["decision"] = {"time": int(time.time()), "text": text}
        self.save()

    def charge_funding(self, now, cost_per_second):
        """Boek financieringskosten sinds de vorige keer."""
        last = self.data.get("funding_time")
        if last is not None:
            self.data["cash"] -= max(0, now - last) * cost_per_second
        self.data["funding_time"] = now
        self.save()

    def set_pending(self, pending):
        self.data["pending"] = pending
        self.save()

    def apply(self, symbol, side, fill, reason):
        """Verwerk een fill en wis de openstaande order in dezelfde schrijfactie."""
        if fill.base > 0:
            positions = self.data["positions"]
            position = positions.setdefault(symbol, {"amount": 0.0, "cost": 0.0})
            # Kopen en shorts sluiten kosten geld; verkopen en shorts openen leveren het op.
            self.data["cash"] += fill.quote if side in ("sell", "short") else -fill.quote
            if side in ("buy", "short"):
                sign = 1 if side == "buy" else -1
                position["amount"] += sign * fill.base
                position["cost"] += sign * fill.quote
            else:
                share = min(1.0, fill.base / abs(position["amount"])) if position["amount"] else 1.0
                position["cost"] *= 1 - share
                position["amount"] *= 1 - share
            if abs(position["amount"]) <= 1e-12:
                del positions[symbol]
            self.data["trades"].append(
                {"time": int(time.time()), "symbol": symbol, "side": side,
                 "amount": fill.base, "quote": fill.quote, "reason": reason}
            )
        self.data["pending"] = None
        self.save()
