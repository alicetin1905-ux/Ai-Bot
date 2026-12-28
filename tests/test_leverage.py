import json
from pathlib import Path

import pytest

from bybit_bot import trader as trader_module
from bybit_bot.config import ConfigError, parse_config
from bybit_bot.dashboard import build_status
from bybit_bot.exchange import BybitSpot
from bybit_bot.ledger import Ledger
from bybit_bot.trader import TradeRefused
from test_bot import CONFIG, make

BTC, ETH = "BTC/USDT", "ETH/USDT"


def plan(symbol, stop, targets=(), trailing=0, start=0):
    return {"symbol": symbol, "stop_loss_pct": stop, "trailing_pct": trailing, "trailing_start_pct": start,
            "take_profits": [{"at_pct": a, "close_pct": c} for a, c in targets]}


GITHUB = json.loads((Path(__file__).parent.parent / "config.github.json").read_text())


@pytest.fixture
def trader(tmp_path, monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(trader_module.time, "time", lambda: clock[0])
    trader = make(tmp_path, **GITHUB)
    trader.clock = clock
    trader.exchange.price = {"BTC/USDT": 100.0, "ETH/USDT": 50.0, "SOL/USDT": 10.0, "XRP/USDT": 2.0}
    return trader


@pytest.mark.parametrize("change", [
    {"mode": "demo"}, {"mode": "live"}, {"region": "eu"}, {"quote": "USDC"}, {"leverage": 0.5}, {"leverage": 13},
])
def test_unsafe_leverage_config_is_rejected(change):
    with pytest.raises(ConfigError):
        parse_config({**CONFIG, **change})


def test_both_configs_share_the_same_strategy():
    assert {**GITHUB, "region": "global"} == CONFIG


def test_stop_loss_costs_about_two_percent_of_the_portfolio(trader):
    for amount in (199, 199, 99):
        trader.buy(BTC, amount)
    with pytest.raises(TradeRefused):
        trader.buy(BTC, 10)  # maximaal 25% positiewaarde
    trader.exchange.price[BTC] = 91.9
    trader.check_stops()
    assert trader.ledger.amount(BTC) == 0
    assert trader.ledger.data["trades"][-1]["reason"] == "stop-loss"
    assert 1955 < trader.ledger.cash < 1960


def test_gap_below_liquidation_loses_exactly_the_margin(trader):
    trader.buy(BTC, 200)
    entry = trader.ledger.entry_price(BTC)
    assert trader.liquidation_price(BTC) == pytest.approx(entry * 0.905)
    trader.exchange.price[BTC] = 50
    trader.check_stops()
    trade = trader.ledger.data["trades"][-1]
    assert trade["reason"] == "liquidatie"
    assert trader.ledger.cash == pytest.approx(2000 - 200 * 1.00055 / 10)


def test_funding_is_charged_over_time(trader):
    trader.buy(BTC, 200)
    trader.check_stops()
    before = trader.ledger.cash
    trader.clock[0] += 8 * 3600
    trader.check_stops()
    assert before - trader.ledger.cash == pytest.approx(200 * 1.00055 * 0.0001)


def test_status_shows_leverage_and_liquidation(trader):
    trader.buy(BTC, 200)
    status = build_status(trader, True)
    assert status["leverage"] == 10 and status["coins"][0]["liquidation_price"] > 90
    assert status["coins"][1]["liquidation_price"] is None


def test_perpetual_markets_are_requested_from_bybit_global():
    client = BybitSpot(parse_config(CONFIG)).client
    assert client.hostname == "bybit.com" and client.options["fetchMarkets"]["types"] == ["linear"]


# --- short ---

def test_short_profits_when_price_falls(trader):
    trader.short(BTC, 199)
    assert trader.ledger.amount(BTC) == pytest.approx(-1.99)
    trader.exchange.price[BTC] = 90
    trader.cover(BTC, 100)
    assert trader.ledger.data["positions"] == {}
    fees = (199 + 179.1) * 0.00055
    assert trader.ledger.cash == pytest.approx(2000 + 19.9 - fees)


def test_partial_cover_keeps_entry_price(trader):
    trader.short(BTC, 199)
    entry = trader.ledger.entry_price(BTC)
    trader.cover(BTC, 50)
    assert trader.ledger.amount(BTC) == pytest.approx(-0.995)
    assert trader.ledger.entry_price(BTC) == pytest.approx(entry)


def test_short_stop_loss_triggers_on_a_rise_only(trader):
    for amount in (199, 199, 99):
        trader.short(BTC, amount)
    trader.exchange.price[BTC] = 90
    trader.check_stops()
    trader.exchange.price[BTC] = 107
    trader.check_stops()
    assert trader.ledger.amount(BTC) < 0
    trader.exchange.price[BTC] = 108.1
    trader.check_stops()
    trade = trader.ledger.data["trades"][-1]
    assert (trade["side"], trade["reason"]) == ("cover", "stop-loss")
    assert 1955 < trader.ledger.cash < 1960


def test_short_liquidation_loses_exactly_the_margin(trader):
    trader.short(BTC, 200 * 0.99)
    assert trader.liquidation_price(BTC) == pytest.approx(trader.ledger.entry_price(BTC) * 1.095)
    trader.exchange.price[BTC] = 150
    trader.check_stops()
    assert trader.ledger.data["trades"][-1]["reason"] == "liquidatie"
    assert trader.ledger.cash == pytest.approx(2000 - 198 * (1 - 0.00055) / 10)


def test_long_and_short_both_count_towards_limits(trader):
    trader.trades_left = 99
    trader.exchange.price["XRP/USDT"] = 2.0
    for action, symbol in ((trader.buy, BTC), (trader.short, ETH)):
        for amount in (199, 199, 99):
            action(symbol, amount)
        with pytest.raises(TradeRefused):
            action(symbol, 20)  # 25% per munt
    trader.short("SOL/USDT", 199)
    with pytest.raises(TradeRefused):
        trader.short("XRP/USDT", 20)  # 60% totaal


def test_direction_rules(trader):
    trader.short(BTC, 100)
    for action, value in ((trader.buy, 50), (trader.sell, 50), (trader.cover, 101)):
        with pytest.raises(TradeRefused):
            action(BTC, value)
    trader.cover(BTC, 100)
    trader.buy(BTC, 100)
    with pytest.raises(TradeRefused):
        trader.short(BTC, 50)


def test_daily_loss_blocks_shorts(trader):
    trader.ledger.start_day("x", 2000)
    trader.buy(BTC, 100)
    trader.ledger.data["cash"] -= 150
    with pytest.raises(TradeRefused, match="dagverlies"):
        trader.short(ETH, 50)


def test_short_pays_no_funding(trader):
    trader.short(BTC, 100)
    trader.check_stops()
    before = trader.ledger.cash
    trader.clock[0] += 86400
    trader.check_stops()
    assert trader.ledger.cash == before


def test_spot_never_shorts(tmp_path):
    spot = make(tmp_path)
    with pytest.raises(TradeRefused, match="spot"):
        spot.short("BTC/USDC", 50)
    from bybit_bot.agent import build_tools
    from bybit_bot.claude_cli import schema
    assert len(build_tools(spot)) == 3
    assert "short" not in json.dumps(schema(["BTC/USDC"], False))


def test_claude_can_short(trader):
    from bybit_bot.claude_cli import carry_out
    decision = {"summary": "ok", "trades": [
        {"action": "short", "symbol": BTC, "value": 100, "reason": "dalend"},
        {"action": "cover", "symbol": ETH, "value": 100, "reason": "x"}],
        "exits": [plan(BTC, 5), plan(ETH, 5)]}
    text = carry_out(trader, decision)
    assert trader.ledger.amount(BTC) == -1 and "Sluiten short ETH/USDT geweigerd" in text
    assert "Exitplan ETH/USDT geweigerd" in text and trader.exits(BTC)["stop"] == 5


@pytest.mark.parametrize("action,close,hold,hit", [("buy", "sell", 115, 116.2), ("short", "cover", 85, 83.8)])
def test_take_profit_closes_at_sixteen_percent(trader, action, close, hold, hit):
    getattr(trader, action)(BTC, 199)
    trader.trades_left = 0
    trader.exchange.price[BTC] = hold
    trader.check_stops()
    assert trader.ledger.amount(BTC) != 0
    trader.exchange.price[BTC] = hit
    trader.check_stops()
    trade = trader.ledger.data["trades"][-1]
    assert (trade["side"], trade["reason"]) == (close, "take-profit")
    assert trader.ledger.cash == pytest.approx(2032, abs=0.5)


# --- exitplan ---

def move(trader, price):
    trader.exchange.price[BTC] = price
    trader.check_stops()
    return trader.ledger.amount(BTC)


@pytest.mark.parametrize("bad", [
    plan(BTC, 8.1), plan(BTC, 0), plan(BTC, -1), plan(BTC, float("nan")), plan(ETH, 5),
    plan(BTC, 5, [(5, 101)]), plan(BTC, 5, [(0, 50)]), plan(BTC, 5, [(i, 10) for i in (1, 2, 3, 4)]),
    plan(BTC, 5, trailing=100), plan(BTC, 5, trailing=-1),
])
def test_exit_plan_cannot_exceed_limits(trader, bad):
    trader.buy(BTC, 100)
    with pytest.raises(TradeRefused):
        trader.set_exits(**bad)
    assert trader.exits(BTC)["stop"] == 8


@pytest.mark.parametrize("action,sign", [("buy", 1), ("short", -1)])
def test_partial_targets_then_trailing(trader, action, sign):
    at = lambda pct: 100 * (1 + sign * pct / 100)
    getattr(trader, action)(BTC, 100)
    trader.set_exits(**plan(BTC, 5, [(12, 50), (6, 50)], trailing=4, start=5))
    assert abs(move(trader, at(4.5))) == 1  # trailing nog niet actief
    assert "best" not in trader.ledger.data["positions"][BTC]
    assert abs(move(trader, at(6.5))) == pytest.approx(0.5)
    assert abs(move(trader, at(6.5))) == pytest.approx(0.5)  # zelfde stap niet nog eens
    assert abs(move(trader, at(12.5))) == pytest.approx(0.25)
    assert abs(move(trader, at(10))) == pytest.approx(0.25)
    assert move(trader, at(7)) == 0
    assert [t["reason"] for t in trader.ledger.data["trades"][1:]] == ["take-profit", "take-profit", "trailing stop"]


def test_price_jump_runs_all_targets_at_once(trader):
    trader.buy(BTC, 100)
    trader.set_exits(**plan(BTC, 5, [(5, 50), (10, 100)]))
    assert move(trader, 111) == 0


def test_tighter_stop_and_new_plan_keep_trailing_level(trader):
    trader.buy(BTC, 100)
    trader.set_exits(**plan(BTC, 3, trailing=5))
    move(trader, 110)
    trader.set_exits(**plan(BTC, 3, trailing=5))  # opnieuw instellen laat de trail niet zakken
    move(trader, 106)
    assert trader.exit_prices(BTC)["trailing_stop"] == pytest.approx(104.5)
    assert move(trader, 104.4) == 0
    trader.buy(BTC, 100)
    trader.set_exits(**plan(BTC, 3))
    assert move(trader, 104.4 * 0.965) == 0


def test_plan_survives_restart_and_failed_target_is_retried(trader):
    trader.buy(BTC, 100)
    trader.set_exits(**plan(BTC, 5, [(5, 50)]))
    trader.ledger = Ledger(trader.ledger.path, 1)
    real, trader._execute = trader._execute, lambda *a: 1 / 0
    assert move(trader, 106) == 1
    trader._execute = real
    assert move(trader, 106) == pytest.approx(0.5)


def test_status_contains_exit_prices(trader):
    trader.buy(BTC, 100)
    coins = build_status(trader, False)["coins"]
    assert coins[0]["exits"]["targets"][0]["close_pct"] == 100 and coins[1]["exits"] is None
