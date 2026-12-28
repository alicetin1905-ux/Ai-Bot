import json
from pathlib import Path

import pytest

from bybit_bot import trader as trader_module
from bybit_bot.config import ConfigError, parse_config
from bybit_bot.dashboard import build_status
from bybit_bot.exchange import BybitSpot
from bybit_bot.trader import TradeRefused
from test_bot import CONFIG, make

BTC, ETH = "BTC/USDT", "ETH/USDT"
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
