"""Publiceert de botstatus naar GitHub, zodat het dashboard op GitHub Pages hem kan tonen.

De status is openbaar. In live-modus worden daarom standaard alleen percentages van
het startbudget gedeeld, en geen teksten van het AI-model (die kunnen bedragen noemen).
"""

import json
import logging
import os
import threading
import time

import requests

from .config import ConfigError

log = logging.getLogger("bybit_bot")
BRANCH = "dashboard-data"
PUBLISH_SECONDS = 120
TICK_SECONDS = 1800  # ruim genoeg voor vertraagde GitHub-planning


def build_status(trader, show_amounts, update_seconds=PUBLISH_SECONDS, ai_connected=True, now=None):
    now = int(now or time.time())
    config, ledger, bids = trader.config, trader.ledger, trader.bids()
    equity = ledger.equity(bids)
    blocked = trader.buy_block(equity)
    ledger.record_equity(now, equity)
    data = ledger.data
    scale = 1 if show_amounts else 100 / data["budget"]
    decision = data["decision"]
    return {
        "updated": now,
        "update_seconds": update_seconds,
        "ai_connected": ai_connected,
        "mode": config.mode,
        "region": config.region,
        "quote": config.quote,
        "leverage": config.leverage,
        "unit": config.quote if show_amounts else "%",
        "interval_minutes": config.decision_interval_minutes,
        "budget": data["budget"] * scale,
        "cash": data["cash"] * scale,
        "equity": equity * scale,
        "day_start_equity": data["day_start_equity"] * scale,
        "buying_blocked": blocked,
        "pending_order": bool(data["pending"]),
        "coins": [
            {"coin": s.split("/")[0], "bid": bids[s], "amount": ledger.amount(s) * scale,
             "entry_price": ledger.entry_price(s), "liquidation_price": trader.liquidation_price(s),
             "exits": trader.exit_prices(s)}
            for s in config.symbols
        ],
        "history": [[t, round(value * scale, 4)] for t, value in data["history"]],
        "trades": [
            {"time": t["time"], "coin": t["symbol"].split("/")[0], "side": t["side"],
             "price": t["quote"] / t["amount"], "value": t["quote"] * scale,
             "reason": t["reason"] if show_amounts or t["reason"] in ("stop-loss", "take-profit", "trailing stop", "liquidatie") else ""}
            for t in data["trades"][-50:]
        ],
        "decision": decision and {**decision, "text": decision["text"] if show_amounts else ""},
    }


class Publisher:
    def __init__(self, repo, token, show_amounts):
        self.url, self.show_amounts = f"https://api.github.com/repos/{repo}/git", show_amounts
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        self.next_publish, self.thread = 0.0, None

    def publish(self, trader, force=False, update_seconds=PUBLISH_SECONDS, ai_connected=True):
        """Verstuurt op de achtergrond, zodat GitHub de stop-loss-bewaking niet ophoudt."""
        if self.thread and self.thread.is_alive():
            return
        if not force and time.monotonic() < self.next_publish:
            return
        self.next_publish = time.monotonic() + PUBLISH_SECONDS
        content = json.dumps(build_status(trader, self.show_amounts, update_seconds, ai_connected), allow_nan=False)
        self.thread = threading.Thread(target=self._send, args=(content,), daemon=True)
        self.thread.start()

    def wait(self):
        if self.thread:
            self.thread.join(60)

    def _request(self, method, path, body):
        return requests.request(method, f"{self.url}/{path}", json=body, headers=self.headers, timeout=10)

    def _create(self, path, body):
        response = self._request("POST", path, body)
        response.raise_for_status()
        return response.json()

    def _send(self, content):
        # Eén commit zonder voorganger: de branch blijft klein in plaats van te groeien.
        try:
            tree = self._create("trees", {"tree": [
                {"path": "status.json", "mode": "100644", "type": "blob", "content": content}]})
            commit = self._create("commits", {"message": "Botstatus", "tree": tree["sha"], "parents": []})
            update = self._request("PATCH", f"refs/heads/{BRANCH}", {"sha": commit["sha"], "force": True})
            if update.status_code in (404, 422):  # branch bestaat nog niet
                self._create("refs", {"ref": f"refs/heads/{BRANCH}", "sha": commit["sha"]})
            else:
                update.raise_for_status()
        except (requests.RequestException, KeyError, ValueError) as error:
            log.warning("Dashboard bijwerken mislukt: %s", error)


def make_publisher(config):
    token, repo = os.getenv("DASHBOARD_GITHUB_TOKEN"), os.getenv("DASHBOARD_REPO")
    if not token:
        return None
    if not repo or repo.count("/") != 1:
        raise ConfigError("Vul in .env DASHBOARD_REPO in als eigenaar/repository")
    show_amounts = config.mode != "live" or os.getenv("DASHBOARD_LIVE_BEDRAGEN") == "ja"
    return Publisher(repo, token, show_amounts)
