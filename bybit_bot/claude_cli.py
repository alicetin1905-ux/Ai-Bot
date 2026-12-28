"""Beslissingen via Claude Code, op je eigen Claude-abonnement.

Claude krijgt geen tools: het antwoord is een lijst voorstellen die de Trader
stuk voor stuk tegen de risicolimieten houdt.
"""

import json
import os
import shutil
import subprocess
import tempfile

from .config import ConfigError
from .trader import TradeRefused

TIMEOUT_SECONDS = 180
# Handels- en publicatiesleutels gaan Claude niets aan. Een API-key zou bovendien
# voorrang krijgen op het abonnement en apart worden afgerekend.
HIDDEN_ENV = ("BYBIT_", "DASHBOARD_", "OPENAI_", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GITHUB_TOKEN")

INSTRUCTIONS = """
Return your decision as structured output:
- trades: executed in order, may be empty. For "buy", value is the position value to buy, in quote currency.
  For "sell", value is the percentage (0-100) of the current long to sell.
{short}- exits: exit plans to set or replace, applied after the trades. Give one for every position you open.
  Leave out positions whose plan should stay as it is.
- summary: a short explanation of your decision, in Dutch.
"""


SHORT_INSTRUCTIONS = """\
  For "short", value is the position value to short, in quote currency.
  For "cover", value is the percentage (0-100) of the current short to close.
"""
VERBS = {"buy": "Aankoop", "sell": "Verkoop", "short": "Short", "cover": "Sluiten short"}


def schema(symbols, shorting):
    trade = {
        "action": {"type": "string", "enum": ["buy", "sell", "short", "cover"] if shorting else ["buy", "sell"]},
        "symbol": {"type": "string", "enum": list(symbols)},
        "value": {"type": "number"},
        "reason": {"type": "string"},
    }
    number = {"type": "number"}
    target = {"at_pct": number, "close_pct": number}
    exit_plan = {
        "symbol": trade["symbol"], "stop_loss_pct": number,
        "take_profits": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": list(target), "properties": target}},
        "trailing_pct": number, "trailing_start_pct": number,
    }
    return {
        "type": "object", "additionalProperties": False, "required": ["trades", "exits", "summary"],
        "properties": {
            "trades": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": list(trade), "properties": trade}},
            "exits": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": list(exit_plan), "properties": exit_plan}},
            "summary": {"type": "string"},
        },
    }


class ClaudeCli:
    def __init__(self, model):
        self.model = model
        self.path = shutil.which("claude")
        if not self.path:
            raise ConfigError("Claude Code is niet geïnstalleerd; zie README, onderdeel AI-model.")

    def ask(self, system_prompt, message, symbols, shorting):
        instructions = INSTRUCTIONS.format(short=SHORT_INSTRUCTIONS if shorting else "")
        command = [
            self.path, "-p", "--model", self.model, "--tools", "", "--setting-sources", "",
            "--strict-mcp-config", "--no-session-persistence", "--output-format", "json",
            "--system-prompt", system_prompt + instructions,
            "--json-schema", json.dumps(schema(symbols, shorting)),
        ]
        env = {k: v for k, v in os.environ.items() if not k.startswith(HIDDEN_ENV)}
        with tempfile.TemporaryDirectory() as empty:  # geen projectbestanden meelezen
            result = subprocess.run(command, input=message, capture_output=True, text=True,
                                    encoding="utf-8", timeout=TIMEOUT_SECONDS, cwd=empty, env=env)
        try:
            answer = json.loads(result.stdout)
        except ValueError:
            raise RuntimeError(f"Claude gaf geen geldig antwoord: {(result.stderr or result.stdout)[:300]}") from None
        if answer.get("is_error") or not answer.get("structured_output"):
            raise RuntimeError(f"Claude kon niet beslissen: {str(answer.get('result'))[:300]}")
        return answer["structured_output"]


def carry_out(trader, decision):
    """Voer de voorstellen uit; weigeringen komen in de uitleg te staan."""
    lines = [decision["summary"]]
    for trade in decision["trades"]:
        try:
            getattr(trader, trade["action"])(trade["symbol"], trade["value"], trade["reason"])
        except TradeRefused as error:
            lines.append(f"{VERBS[trade['action']]} {trade['symbol']} geweigerd: {error}")
    for plan in decision["exits"]:
        try:
            trader.set_exits(**plan)
        except TradeRefused as error:
            lines.append(f"Exitplan {plan['symbol']} geweigerd: {error}")
    return "\n".join(lines)
