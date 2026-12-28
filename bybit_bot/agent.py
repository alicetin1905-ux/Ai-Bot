"""De AI-agent: krijgt een marktoverzicht en handelt via twee begrensde tools."""

import json

from typing_extensions import TypedDict

from langchain.agents import create_agent
from langchain_core.tools import tool

from .claude_cli import ClaudeCli, carry_out
from .trader import TradeRefused

# Aangepast van HKUDS/AI-Trader, prompts/agent_prompt_crypto.py (MIT, zie NOTICE).
SYSTEM_PROMPT = """
You are a cryptocurrency trading assistant managing a small portfolio on Bybit.

Goals:
- Grow the portfolio over the long term while limiting losses.
- Consider trend, momentum and volatility for each coin, using the data provided.

Rules:
- {market} Allowed symbols: {symbols}.
- Doing nothing is a valid decision.
- You decide when to open, reduce and close. You also manage an exit plan per open position, which the bot
  executes between your decisions (you decide every {hours:g} hours):
  - stop_loss_pct: loss at which the whole position closes, at most {max_stop:g}.
  - take_profits: up to 3 steps. at_pct is the gain, close_pct the part of the then remaining position to close.
  - trailing_pct: close the whole position when price retraces this much from its best level; 0 disables it.
    trailing_start_pct is the gain at which trailing begins.
  All these percentages are price moves from the average entry, not returns on margin. A new plan replaces the old
  one. Without a plan the bot uses a {max_stop:g}% stop and a full take-profit at {default_target:g}%.
  Keep stops outside normal volatility (see atr14_pct) and only change a plan for a good reason.
- Limits are enforced in code. If a trade is refused, do not try to work around it.
"""
SPOT = "Long-only spot. No leverage, no shorting. A round trip costs roughly 0.2% in fees."
PERPETUAL = (
    "USDT perpetuals at {leverage:g}x leverage. You may go long or short; one direction per coin at a time, so close a "
    "position before reversing it. Never short just to have a position: a short loses when the price rises. All amounts and percentage limits refer to "
    "the full position value (notional), not to margin. A round trip costs roughly 0.11% of the position value, plus "
    "funding. A position is liquidated when the price reaches its liquidation_price. "
    "In the data, a negative held amount is a short."
)
TOOL_RULES = """
Trade only by calling the tools; trades described in text are not executed.
Finish with a short explanation of your decision, in Dutch.
"""


def indicators(candles):
    """Kerncijfers uit [tijd, open, hoog, laag, slot, volume]-candles."""
    closes = [c[4] for c in candles]
    if len(closes) < 21:
        raise ValueError("te weinig candles")
    changes = [b - a for a, b in zip(closes[-15:-1], closes[-14:])]
    gain, loss = sum(max(c, 0) for c in changes), sum(max(-c, 0) for c in changes)
    ranges = [max(c[2], p[4]) - min(c[3], p[4]) for p, c in zip(candles[-15:-1], candles[-14:])]
    return {
        "close": closes[-1],
        "change_pct_20": round((closes[-1] / closes[-21] - 1) * 100, 2),
        "sma20": round(sum(closes[-20:]) / 20, 6),
        "rsi14": round(100 * gain / (gain + loss), 1) if gain + loss else 50.0,
        "atr14_pct": round(sum(ranges) / 14 / closes[-1] * 100, 2),
        "recent_closes": closes[-10:],
    }


def snapshot(trader):
    ledger, bids = trader.ledger, trader.bids()
    equity = ledger.equity(bids)
    return {
        **({"cash": round(ledger.cash, 2)} if trader.config.leverage == 1 else {
            "leverage": trader.config.leverage, "position_value_total": round(trader.exposure(bids), 2)}),
        "equity": round(equity, 2),
        "new_positions_blocked": trader.buy_block(equity),
        "limits": vars(trader.risk),
        "coins": {
            symbol: {
                "bid": bids[symbol],
                "held": ledger.amount(symbol),
                "held_value": round(ledger.amount(symbol) * bids[symbol], 2),
                "entry_price": ledger.entry_price(symbol),
                **({"liquidation_price": trader.liquidation_price(symbol)} if trader.config.leverage > 1 else {}),
                **({"exit_plan": trader.exits(symbol), "exit_prices": trader.exit_prices(symbol)}
                   if ledger.amount(symbol) else {}),
                **{tf: indicators(trader.exchange.candles(symbol, tf, 60)) for tf in ("1h", "1d")},
            }
            for symbol in trader.config.symbols
        },
    }


class Target(TypedDict):
    at_pct: float
    close_pct: float


def build_tools(trader):
    def attempt(action, *args):
        try:
            fill = action(*args)
            return f"Executed: {fill.base} coins for {fill.quote:.2f}."
        except TradeRefused as error:
            return f"Refused: {error}"

    @tool
    def buy_crypto(symbol: str, quote_amount: float, reason: str) -> str:
        """Buy a coin at market price for quote_amount (position value in quote currency)."""
        return attempt(trader.buy, symbol, quote_amount, reason)

    @tool
    def sell_crypto(symbol: str, percent: float, reason: str) -> str:
        """Sell percent (0-100) of the current position in a coin at market price."""
        return attempt(trader.sell, symbol, percent, reason)

    @tool
    def short_crypto(symbol: str, quote_amount: float, reason: str) -> str:
        """Open or increase a short at market price for quote_amount (position value in quote currency)."""
        return attempt(trader.short, symbol, quote_amount, reason)

    @tool
    def cover_crypto(symbol: str, percent: float, reason: str) -> str:
        """Close percent (0-100) of the current short in a coin at market price."""
        return attempt(trader.cover, symbol, percent, reason)

    @tool
    def set_exits(symbol: str, stop_loss_pct: float, take_profits: list[Target],
                  trailing_pct: float = 0, trailing_start_pct: float = 0) -> str:
        """Set or replace the exit plan of an open position."""
        try:
            trader.set_exits(symbol, stop_loss_pct, take_profits, trailing_pct, trailing_start_pct)
            return "Exit plan saved."
        except TradeRefused as error:
            return f"Refused: {error}"

    tools = [buy_crypto, sell_crypto, set_exits]
    return tools + [short_crypto, cover_crypto] if trader.config.leverage > 1 else tools


def decide(trader, model):
    """Eén beslisronde. Geen automatische herhaling: die zou orders kunnen verdubbelen."""
    trader.start_cycle()
    message = "Current portfolio and market data:\n" + json.dumps(snapshot(trader))
    market = SPOT if trader.config.leverage == 1 else PERPETUAL.format(leverage=trader.config.leverage)
    system_prompt = SYSTEM_PROMPT.format(
        market=market, symbols=", ".join(trader.config.symbols), max_stop=trader.risk.stop_loss_pct,
        default_target=trader.risk.take_profit_pct, hours=trader.config.decision_interval_minutes / 60)
    if isinstance(model, ClaudeCli):
        return carry_out(trader, model.ask(system_prompt, message, trader.config.symbols, trader.config.leverage > 1))
    agent = create_agent(
        model, tools=build_tools(trader),
        system_prompt=system_prompt + TOOL_RULES,
    )
    result = agent.invoke(
        {"messages": [{"role": "user", "content": message}]},
        {"recursion_limit": 25},
    )
    return result["messages"][-1].text
