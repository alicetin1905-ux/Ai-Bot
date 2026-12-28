"""Gebruik: python -m bybit_bot {check,once,tick,run,status}"""

import argparse
import logging
import os
import sys
import time
from pathlib import Path

import ccxt
from dotenv import load_dotenv
from filelock import FileLock, Timeout

from .config import ConfigError, load_config
from .dashboard import TICK_SECONDS, make_publisher
from .exchange import BybitSpot
from .ledger import Ledger
from .trader import Trader

log = logging.getLogger("bybit_bot")
RETRY_DECISION_SECONDS = 900  # na een mislukte beslissing


def require_env(*names):
    missing = [name for name in names if not os.getenv(name)]
    if missing:
        raise ConfigError(f"Vul in .env in: {', '.join(missing)}")


def make_model(config):
    if config.ai_provider == "claude":
        from .claude_cli import ClaudeCli

        return ClaudeCli(config.model)
    from langchain_openai import ChatOpenAI

    require_env("OPENAI_API_KEY")
    return ChatOpenAI(
        model=config.model, api_key=os.environ["OPENAI_API_KEY"],
        base_url=os.getenv("OPENAI_API_BASE") or None, timeout=60, max_retries=2,
    )


def make_trader(config, state_dir):
    if config.mode != "paper":
        require_env("BYBIT_API_KEY", "BYBIT_API_SECRET")
    if config.mode == "live" and os.getenv("LIVE_TRADING_BEVESTIGD") != "ja":
        raise ConfigError("mode is live (echt geld). Zet LIVE_TRADING_BEVESTIGD=ja in .env om dit te bevestigen.")
    exchange = BybitSpot(config, os.getenv("BYBIT_API_KEY", ""), os.getenv("BYBIT_API_SECRET", ""))
    ledger = Ledger(ledger_path(config, state_dir), config.budget)
    return Trader(config, exchange, ledger)


def ledger_path(config, state_dir):
    leverage = f"-{config.leverage:g}x" if config.leverage > 1 else ""
    return Path(state_dir) / f"{config.mode}-{config.region}-{config.quote}{leverage}.json"


def show_status(trader):
    ledger, bids = trader.ledger, trader.bids()
    equity, leverage = ledger.equity(bids), trader.config.leverage
    print(f"Modus {trader.config.mode} {leverage:g}x | waarde {equity:.2f} | "
          f"vrij {equity - trader.exposure(bids) / leverage:.2f} {trader.config.quote} | startbudget {ledger.data['budget']:.2f}")
    for symbol, bid in bids.items():
        print(f"  {symbol:<10} prijs {bid:<12g} positie {ledger.amount(symbol):.8g}")
    if ledger.pending:
        print(f"  Onbevestigde order: {ledger.pending}")


def ai_round(trader, model):
    from .agent import decide

    if not trader.resolve_pending():
        log.warning("Beslisronde overgeslagen: er staat nog een onbevestigde order open")
        return
    text = decide(trader, model)
    trader.ledger.set_decision(text)
    log.info("AI: %s", text)


def decision_due(trader):
    last = trader.ledger.data["decision"]
    # 5 minuten speling, anders schuift de beslissing bij een planner steeds een ronde op.
    return not last or time.time() - last["time"] >= trader.config.decision_interval_minutes * 60 - 300


def tick(trader, model, publisher=None):
    """Eén korte ronde: exits altijd, AI alleen als het tijd is. Zonder model alleen bewaken en publiceren."""
    trader.check_stops()
    ok = True
    if model and decision_due(trader):
        try:
            ai_round(trader, model)
        except Exception:  # status moet ook na een modelfout gepubliceerd worden
            log.exception("Beslisronde mislukt")
            ok = False
    if publisher:
        publisher.publish(trader, force=True, update_seconds=TICK_SECONDS, ai_connected=model is not None)
        publisher.wait()
    trader.ledger.save()
    show_status(trader)
    return ok


def run(trader, model, publisher=None):
    next_attempt = 0.0
    while True:
        try:
            trader.check_stops()
            decide_now = decision_due(trader) and time.monotonic() >= next_attempt
            if decide_now:
                next_attempt = time.monotonic() + RETRY_DECISION_SECONDS
                ai_round(trader, model)
            if publisher:
                publisher.publish(trader, force=decide_now)
        except Exception:  # netwerk- of modelfout mag de stop-loss-bewaking niet beëindigen
            log.exception("Ronde mislukt; de bot gaat door")
        time.sleep(trader.config.stop_check_seconds)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="bybit_bot")
    parser.add_argument("command", choices=("check", "once", "tick", "run", "status"))
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--state-dir", default="state")
    parser.add_argument("--zonder-ai", action="store_true", help="alleen bij tick: bewaken en publiceren")
    args = parser.parse_args(argv)
    if args.zonder_ai and args.command != "tick":
        parser.error("--zonder-ai werkt alleen met tick")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    load_dotenv(Path.cwd() / ".env")

    try:
        config = load_config(args.config)
        trader = make_trader(config, args.state_dir)
        model = make_model(config) if args.command in ("once", "tick", "run") and not args.zonder_ai else None
        publisher = make_publisher(config)
        trader.exchange.connect()
        if args.command == "status":
            show_status(trader)
            return 0
        if config.mode != "paper":
            free = trader.exchange.check_account().get(config.quote) or 0
            print(f"Bybit-account bereikbaar, vrij saldo: {free} {config.quote}")
        if args.command == "check":
            show_status(trader)
            print("Verbinding met Bybit in orde.")
            return 0

        lock_path = ledger_path(config, args.state_dir).with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(lock_path, timeout=0):
            # Opnieuw lezen: een vorige instantie kan het bestand intussen gewijzigd hebben.
            trader.ledger = Ledger(trader.ledger.path, config.budget)
            if args.command == "tick":
                return 0 if tick(trader, model, publisher) else 1
            if args.command == "once":
                trader.check_stops()
                ai_round(trader, model)
                if publisher:
                    publisher.publish(trader, force=True)
                    publisher.wait()
                show_status(trader)
            else:
                log.info("Bot gestart in modus %s voor %s", config.mode, ", ".join(config.symbols))
                run(trader, model, publisher)
        return 0
    except KeyboardInterrupt:
        print("Gestopt. Let op: open posities blijven staan en de stop-loss werkt nu niet.")
        return 0
    except Timeout:
        print("De bot draait al met deze instellingen.", file=sys.stderr)
    except ccxt.NetworkError as error:
        print(f"Fout: geen verbinding met Bybit ({error}).\n"
              "Controleer je internet en of Bybit in de regio van deze computer of server beschikbaar is.",
              file=sys.stderr)
    except (ConfigError, ccxt.BaseError, RuntimeError, OSError, ValueError) as error:
        print(f"Fout: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
