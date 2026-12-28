import json
import stat

import pytest

from bybit_bot.agent import decide
from bybit_bot.claude_cli import ClaudeCli
from bybit_bot.config import ConfigError
from test_bot import BTC, ETH, make


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    """Zet een nep-'claude' in PATH die zijn omgeving opslaat en een vast antwoord geeft."""
    folder = tmp_path / "bin"
    folder.mkdir()

    def install(answer):
        (folder / "answer").write_text(answer if isinstance(answer, str) else json.dumps(answer))
        script = folder / "claude"
        script.write_text(f'#!/bin/sh\nenv > "{folder}/env"\ncat > "{folder}/stdin"\ncat "{folder}/answer"\n')
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin")
        return ClaudeCli("sonnet"), folder

    return install


def test_trades_pass_through_limits(tmp_path, fake_claude):
    trades = [{"action": "buy", "symbol": BTC, "value": 80, "reason": "trend"},
              {"action": "buy", "symbol": ETH, "value": 900, "reason": "alles"},
              {"action": "sell", "symbol": ETH, "value": 50, "reason": "x"}]
    model, folder = fake_claude({"is_error": False, "structured_output": {"trades": trades, "exits": [], "summary": "Koop BTC"}})
    trader = make(tmp_path)
    text = decide(trader, model)
    assert trader.ledger.cash == 920 and len(trader.ledger.data["trades"]) == 1
    assert text.startswith("Koop BTC") and "Aankoop ETH/USDC geweigerd" in text and "Verkoop ETH/USDC geweigerd" in text
    assert '"cash": 1000' in (folder / "stdin").read_text()


def test_secrets_are_hidden_but_login_token_is_passed(tmp_path, fake_claude, monkeypatch):
    for name in ("BYBIT_API_SECRET", "DASHBOARD_GITHUB_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "geheim")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "abonnement")
    model, folder = fake_claude({"structured_output": {"trades": [], "exits": [], "summary": "ok"}})
    assert decide(make(tmp_path), model) == "ok"
    env = (folder / "env").read_text()
    assert "geheim" not in env and "CLAUDE_CODE_OAUTH_TOKEN=abonnement" in env


@pytest.mark.parametrize("answer", ["Not logged in", {"is_error": True, "result": "limiet"}, {"result": "tekst"}])
def test_failed_answer_never_trades(tmp_path, fake_claude, answer):
    trader = make(tmp_path)
    with pytest.raises(RuntimeError):
        decide(trader, fake_claude(answer)[0])
    assert trader.ledger.cash == 1000


def test_missing_claude_is_explained(monkeypatch):
    monkeypatch.setenv("PATH", "/nergens")
    with pytest.raises(ConfigError, match="Claude Code"):
        ClaudeCli("sonnet")
