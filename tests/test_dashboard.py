import json

import pytest

from bybit_bot import dashboard
from bybit_bot.config import ConfigError, parse_config
from bybit_bot.dashboard import Publisher, build_status, make_publisher
from bybit_bot.ledger import Ledger
from test_bot import BTC, RAW, make


def traded(tmp_path):
    trader = make(tmp_path, budget=2000)
    trader.buy(BTC, 100, "AI: ik heb 2000 USDC")
    trader.ledger.set_decision("Cash is 1900 USDC")
    return trader


def test_status_with_amounts(tmp_path):
    status = build_status(traded(tmp_path), True, now=1000)
    assert status["cash"] == 1900 and status["unit"] == "USDC"
    assert status["history"] == [[1000, pytest.approx(1999.9)]]
    assert [c["coin"] for c in status["coins"]] == ["BTC", "ETH", "SOL", "XRP"]
    assert status["trades"][0]["reason"].startswith("AI")


def test_private_status_contains_no_amounts_or_ai_text(tmp_path):
    status = build_status(traded(tmp_path), False, now=1000)
    assert (status["budget"], status["cash"], status["unit"]) == (100, 95, "%")
    assert status["trades"][0]["value"] == 5
    assert "USDC" not in json.dumps({**status, "quote": ""})
    assert "2000" not in json.dumps(status) and "1900" not in json.dumps(status)


def test_history_is_throttled_and_bounded(tmp_path):
    ledger = Ledger(tmp_path / "s.json", 100)
    for i in range(2000):
        ledger.data["history"].append([i, 1])
    ledger.record_equity(2000, 1)
    assert len(ledger.data["history"]) == 2000
    ledger.record_equity(9999, 1)
    assert len(ledger.data["history"]) == 1488


def test_old_ledger_file_still_loads(tmp_path):
    ledger = Ledger(tmp_path / "s.json", 100)
    del ledger.data["history"], ledger.data["decision"]
    ledger.save()
    assert Ledger(tmp_path / "s.json", 100).data["history"] == []


@pytest.mark.parametrize("mode,flag,expected", [("paper", "", True), ("live", "", False), ("live", "ja", True)])
def test_live_amounts_are_opt_in(monkeypatch, mode, flag, expected):
    monkeypatch.setenv("DASHBOARD_GITHUB_TOKEN", "t")
    monkeypatch.setenv("DASHBOARD_REPO", "a/b")
    monkeypatch.setenv("DASHBOARD_LIVE_BEDRAGEN", flag)
    config = parse_config({**RAW, "mode": mode})
    assert make_publisher(config).show_amounts is expected
    monkeypatch.setenv("DASHBOARD_REPO", "fout")
    with pytest.raises(ConfigError):
        make_publisher(config)
    monkeypatch.delenv("DASHBOARD_GITHUB_TOKEN")
    assert make_publisher(config) is None


class Response:
    def __init__(self, code):
        self.status_code = code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise dashboard.requests.HTTPError(str(self.status_code))

    def json(self):
        return {"sha": "abc"}


@pytest.mark.parametrize("patch_code,last", [(200, "PATCH"), (422, "POST"), (401, "PATCH")])
def test_publish_touches_only_the_data_branch(tmp_path, monkeypatch, patch_code, last):
    calls = []

    def request(method, url, json, headers, timeout):
        calls.append((method, url, json))
        return Response(patch_code if method == "PATCH" else 201)

    monkeypatch.setattr(dashboard.requests, "request", request)
    publisher = Publisher("a/b", "t", True)
    trader = traded(tmp_path)
    publisher.publish(trader)
    publisher.wait()
    assert calls[-1][0] == last
    assert all("dashboard-data" in str(c) for c in calls if "refs" in c[1])
    count = len(calls)
    publisher.publish(trader)  # te snel: overslaan
    publisher.wait()
    assert len(calls) == count


def test_kraken_is_paper_only():
    assert parse_config({**RAW, "region": "kraken"}).region == "kraken"
    with pytest.raises(ConfigError):
        parse_config({**RAW, "region": "kraken", "mode": "live"})


def test_tick_decides_only_when_due_and_survives_model_errors(tmp_path, monkeypatch):
    from bybit_bot import __main__ as cli
    trader, rounds = make(tmp_path), []

    def ai_round(*_):
        rounds.append(1)
        trader.ledger.set_decision("ok")

    monkeypatch.setattr(cli, "ai_round", ai_round)
    assert cli.tick(trader, object()) and cli.tick(trader, object())
    assert len(rounds) == 1
    trader.ledger.data["decision"]["time"] -= trader.config.decision_interval_minutes * 60 - 200
    monkeypatch.setattr(cli, "ai_round", lambda *_: 1 / 0)
    assert cli.tick(trader, object()) is False
    assert (tmp_path / "s.json").exists()


def test_tick_without_model_only_publishes(tmp_path):
    from bybit_bot import __main__ as cli
    calls = []

    class Recorder:
        def publish(self, trader, **options):
            calls.append(options)

        def wait(self):
            pass

    trader = make(tmp_path)
    assert cli.tick(trader, None, Recorder())
    assert calls[0]["ai_connected"] is False and trader.ledger.data["decision"] is None


def test_run_respects_last_decision_after_restart(tmp_path, monkeypatch):
    from bybit_bot import __main__ as cli
    trader, rounds = make(tmp_path), []
    trader.ledger.set_decision("net besloten")
    monkeypatch.setattr(cli, "ai_round", lambda *_: rounds.append(1))

    def stop(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", stop)
    with pytest.raises(KeyboardInterrupt):
        cli.run(trader, object())
    assert not rounds
    trader.ledger.data["decision"]["time"] = 0
    with pytest.raises(KeyboardInterrupt):
        cli.run(trader, object())
    assert rounds == [1]
