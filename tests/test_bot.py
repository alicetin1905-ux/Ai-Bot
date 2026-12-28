import json
import time
from pathlib import Path

import ccxt
import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from bybit_bot import __main__ as cli
from bybit_bot.agent import build_tools, decide, indicators
from bybit_bot.config import ConfigError, parse_config
from bybit_bot.exchange import BybitSpot, Fill, OrderRejected, OrderUncertain
from bybit_bot.ledger import Ledger
from bybit_bot.trader import Trader, TradeRefused

CONFIG = json.loads((Path(__file__).parent.parent / "config.json").read_text())
RAW = {**CONFIG, "region": "eu", "quote": "USDC", "leverage": 1, "budget": 1000}  # spot
BTC, ETH = "BTC/USDC", "ETH/USDC"


class FakeExchange:
    def __init__(self):
        self.price = {"BTC/USDC": 100.0, "ETH/USDC": 50.0, "SOL/USDC": 10.0, "XRP/USDC": 2.0}
        self.submitted, self.submit_error, self.fill = [], None, None

    def quotes(self, symbol):
        return self.price[symbol], self.price[symbol]

    def candles(self, symbol, timeframe, limit):
        p = self.price[symbol]
        return [[i, p, p * 1.01, p * 0.99, p, 1] for i in range(limit)]

    def round_amount(self, symbol, amount, price):
        return round(amount, 6) if amount * price >= 1 else 0.0

    def submit(self, *order):
        self.submitted.append(order)
        if self.submit_error:
            raise self.submit_error

    def find_fill(self, *_):
        if isinstance(self.fill, Exception):
            raise self.fill
        return self.fill

    def wait_for_fill(self, *args):
        fill = self.find_fill(*args)
        if fill is None:
            raise OrderUncertain("onbekend")
        return fill


def make(tmp_path, **changes):
    config = parse_config({**RAW, **changes})
    trader = Trader(config, FakeExchange(), Ledger(tmp_path / "s.json", config.budget))
    trader.start_cycle()
    return trader


# --- config ---

def test_default_config_is_paper_with_the_four_coins():
    config = parse_config(CONFIG)
    assert (config.mode, config.leverage, config.budget) == ("paper", 10, 2000)
    assert config.symbols == [f"{c}/USDT:USDT" for c in ("BTC", "ETH", "SOL", "XRP")]


@pytest.mark.parametrize("change", [
    {"mode": "lvie"}, {"region": "x"}, {"budget": 0}, {"budget": float("nan")}, {"coins": []}, {"typo": 1},
    {"risk": {**RAW["risk"], "stop_loss_pct": 0}}, {"risk": {**RAW["risk"], "max_order_pct": 101}},
])
def test_bad_config_is_rejected(change):
    with pytest.raises(ConfigError):
        parse_config({**RAW, **change})


def test_live_needs_explicit_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("BYBIT_API_KEY", "k")
    monkeypatch.setenv("BYBIT_API_SECRET", "s")
    monkeypatch.delenv("LIVE_TRADING_BEVESTIGD", raising=False)
    config = parse_config({**RAW, "mode": "live"})
    with pytest.raises(ConfigError, match="echt geld"):
        cli.make_trader(config, tmp_path)
    monkeypatch.setenv("LIVE_TRADING_BEVESTIGD", "ja")
    cli.make_trader(config, tmp_path)


# --- limieten ---

def test_paper_round_trip_costs_fees_and_survives_restart(tmp_path):
    trader = make(tmp_path)
    trader.buy(BTC, 100)
    trader.ledger = Ledger(tmp_path / "s.json", 5)
    assert trader.ledger.amount(BTC) == pytest.approx(0.999)
    trader.sell(BTC, 100)
    assert trader.ledger.amount(BTC) == 0
    assert trader.ledger.cash == pytest.approx(1000 - 0.1 - 0.0999)
    assert not trader.exchange.submitted


@pytest.mark.parametrize("symbol,amount", [
    (BTC, 101), ("DOGE/USDC", 10), (BTC, -5), (BTC, float("nan")), (BTC, float("inf")), (BTC, 0.5),
])
def test_buy_refused(tmp_path, symbol, amount):
    trader = make(tmp_path)
    with pytest.raises(TradeRefused):
        trader.buy(symbol, amount)
    assert trader.ledger.cash == 1000


def test_position_and_total_exposure_limits(tmp_path):
    trader = make(tmp_path)
    trader.trades_left = 99
    for symbol in (BTC, ETH, "SOL/USDC"):
        trader.buy(symbol, 99)
        trader.buy(symbol, 99)
        with pytest.raises(TradeRefused):
            trader.buy(symbol, 60)  # 25% per munt
    with pytest.raises(TradeRefused):
        trader.buy("XRP/USDC", 50)  # 60% totaal


def test_trade_count_limit(tmp_path):
    trader = make(tmp_path)
    for _ in range(4):
        trader.buy(BTC, 10)
    with pytest.raises(TradeRefused, match="aantal"):
        trader.buy(BTC, 10)


def test_daily_loss_blocks_buys_but_not_sells(tmp_path):
    trader = make(tmp_path)
    trader.buy(BTC, 100)
    trader.buy(BTC, 90)
    trader.exchange.price[BTC] = 60
    with pytest.raises(TradeRefused, match="dagverlies"):
        trader.buy(ETH, 20)
    trader.sell(BTC, 50)


def test_drawdown_blocks_buys_on_a_new_day(tmp_path):
    trader = make(tmp_path)
    trader.ledger.data["cash"] = 790
    with pytest.raises(TradeRefused, match="totale"):
        trader.buy(BTC, 20)


def test_stop_loss_sells_only_the_losing_coin_even_without_trades_left(tmp_path):
    trader = make(tmp_path)
    trader.buy(BTC, 90)
    trader.buy(ETH, 90)
    trader.trades_left = 0
    trader.exchange.price[BTC] = 93
    trader.check_stops()
    assert trader.ledger.amount(BTC) > 0
    trader.exchange.price[BTC] = 91
    trader.check_stops()
    assert trader.ledger.amount(BTC) == 0
    assert trader.ledger.amount(ETH) > 0


# --- echte orders ---

def test_only_actual_fill_is_booked(tmp_path):
    trader = make(tmp_path, mode="demo")
    trader.exchange.fill = Fill(0.4, 41)
    trader.buy(BTC, 100)
    assert (trader.ledger.amount(BTC), trader.ledger.cash) == (0.4, 959)


def test_rejected_order_leaves_nothing_behind(tmp_path):
    trader = make(tmp_path, mode="demo")
    trader.exchange.submit_error = OrderRejected("saldo")
    with pytest.raises(TradeRefused):
        trader.buy(BTC, 100)
    assert trader.ledger.pending is None and trader.ledger.cash == 1000


def test_timeout_never_resends_and_is_resolved_after_restart(tmp_path):
    trader = make(tmp_path, mode="demo")
    trader.exchange.submit_error = OrderUncertain("timeout")
    with pytest.raises(TradeRefused):
        trader.buy(BTC, 100)
    with pytest.raises(TradeRefused, match="eerdere order"):
        trader.buy(ETH, 50)
    assert len(trader.exchange.submitted) == 1

    trader.ledger = Ledger(tmp_path / "s.json", 1000)
    assert not trader.resolve_pending()  # nog onbekend: blijven wachten
    trader.exchange.fill = Fill(1, 100)
    assert trader.resolve_pending()
    assert trader.ledger.amount(BTC) == 1 and trader.ledger.cash == 900


def test_unknown_order_expires(tmp_path):
    trader = make(tmp_path, mode="demo")
    trader.ledger.set_pending({"symbol": BTC, "side": "buy", "link_id": "x", "reason": "", "time": time.time() - 999})
    assert trader.resolve_pending()
    assert trader.ledger.pending is None and trader.ledger.cash == 1000


# --- ccxt-koppeling, zonder netwerk ---

def real_exchange(mode="demo", region="eu"):
    config = parse_config({**RAW, "mode": mode, "region": region})
    exchange = BybitSpot(config, "key", "secret")
    calls = []

    def fetch(url, method="GET", headers=None, body=None):
        calls.append((method, url, body))
        if "instruments-info" in url:
            rows = [{"symbol": f"{c}USDC", "baseCoin": c, "quoteCoin": "USDC", "status": "Trading",
                     "marginTrading": "none",
                     "lotSizeFilter": {"basePrecision": "0.0001", "quotePrecision": "0.01",
                                       "minOrderQty": "0.0001", "maxOrderQty": "100000",
                                       "minOrderAmt": "5", "maxOrderAmt": "100000"},
                     "priceFilter": {"tickSize": "0.01"}} for c in config.coins]
            result = {"category": "spot", "list": rows}
        elif "order/create" in url:
            result = {"orderId": "1", "orderLinkId": "link"}
        elif "order/realtime" in url:
            result = {"list": exchange.rows}
        else:
            result = {"list": []}
        return {"retCode": 0, "retMsg": "OK", "result": result, "time": 1}

    exchange.client.fetch = fetch
    exchange.client.has["fetchCurrencies"] = False
    exchange.rows = []
    exchange.connect()
    return exchange, calls


@pytest.mark.parametrize("mode,region,host", [
    ("paper", "eu", "https://api.bybit.eu/"), ("demo", "eu", "https://api-demo.bybit.eu/"),
    ("live", "eu", "https://api.bybit.eu/"), ("demo", "global", "https://api-demo.bybit.com/"),
])
def test_requests_go_to_the_right_host(mode, region, host):
    _, calls = real_exchange(mode, region)
    assert calls and all(url.startswith(host) for _, url, _ in calls)


def test_order_request_is_unleveraged_spot_in_base_units():
    exchange, calls = real_exchange()
    exchange.submit(BTC, "buy", 0.0012, "link")
    body = json.loads(calls[-1][2])
    assert body["category"] == "spot" and body["symbol"] == "BTCUSDC"
    assert (body["side"], body["orderType"], body["marketUnit"]) == ("Buy", "Market", "baseCoin")
    assert body["qty"] == "0.0012" and body["orderLinkId"] == "link" and body["isLeverage"] == 0


def test_amount_rounding_and_minimum():
    exchange, _ = real_exchange()
    assert exchange.round_amount(BTC, 0.00129, 50000) == 0.0012
    assert exchange.round_amount(BTC, 0.00005, 50000) == 0
    assert exchange.round_amount("XRP/USDC", 1, 2) == 0


def test_fill_parsing():
    exchange, _ = real_exchange()
    row = {"orderStatus": "Filled", "cumExecQty": "2", "cumExecValue": "200", "cumExecFee": "0.002"}
    exchange.rows = [row]
    assert exchange.find_fill(BTC, "buy", "x") == Fill(1.998, 200)
    exchange.rows = [{**row, "cumFeeDetail": {"USDC": "0.2"}}]
    assert exchange.find_fill(BTC, "sell", "x") == Fill(2, 199.8)
    exchange.rows = [{**row, "orderStatus": "PartiallyFilled"}]
    with pytest.raises(OrderUncertain):
        exchange.find_fill(BTC, "buy", "x")
    exchange.rows = []
    assert exchange.find_fill(BTC, "buy", "x") is None


@pytest.mark.parametrize("error,expected", [
    (ccxt.RequestTimeout("t"), OrderUncertain), (ccxt.InsufficientFunds("f"), OrderRejected),
])
def test_submit_errors(error, expected):
    exchange, _ = real_exchange()

    def fail(*_, **__):
        raise error

    exchange.client.create_order = fail
    with pytest.raises(expected):
        exchange.submit(BTC, "buy", 1, "x")


# --- agent ---

class ScriptedModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def test_agent_trades_through_limits(tmp_path):
    trader = make(tmp_path)

    def call(i, amount):
        args = {"symbol": BTC, "quote_amount": amount, "reason": "test"}
        return AIMessage("", tool_calls=[{"name": "buy_crypto", "id": str(i), "args": args}])

    model = ScriptedModel(messages=iter([call(1, 900), call(2, 80), AIMessage("klaar")]))
    assert decide(trader, model) == "klaar"
    assert trader.ledger.cash == pytest.approx(920)
    assert len(trader.ledger.data["trades"]) == 1


def test_tool_reports_refusal(tmp_path):
    buy = build_tools(make(tmp_path))[0]
    assert "Refused" in buy.invoke({"symbol": "DOGE/USDC", "quote_amount": 5, "reason": ""})


def test_indicators():
    rising = [[i, i, i + 1, i - 1, i, 1] for i in range(100, 160)]
    result = indicators(rising)
    assert result["rsi14"] == 100 and result["close"] == 159 and result["sma20"] == 149.5


def test_loop_survives_model_failure(tmp_path, monkeypatch):
    trader = make(tmp_path)
    checks = []
    trader.check_stops = lambda: checks.append(1)
    monkeypatch.setattr(cli, "ai_round", lambda *_: 1 / 0)

    def sleep(_):
        if len(checks) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        cli.run(trader, None)
    assert len(checks) == 3
