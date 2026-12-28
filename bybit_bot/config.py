"""Laadt en controleert config.json. Onbekende of onveilige waarden stoppen de bot."""

import json
import math
from dataclasses import dataclass, fields
from pathlib import Path

MODES = ("paper", "demo", "live")
# "kraken" levert alleen koersen voor paper trading waar Bybit niet bereikbaar is.
REGIONS = {"eu": "bybiteu", "global": "bybit", "kraken": "kraken"}
MAINTENANCE_MARGIN = 0.005  # liquidatie als de marge tot dit deel van de positie is gezakt
AI_PROVIDERS = ("claude", "openai")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Risk:
    max_order_pct: float
    max_position_pct: float
    max_total_exposure_pct: float
    stop_loss_pct: float
    take_profit_pct: float
    max_daily_loss_pct: float
    max_drawdown_pct: float
    max_trades_per_cycle: int


@dataclass(frozen=True)
class Config:
    mode: str
    region: str
    quote: str
    leverage: float  # 1 = spot, hoger = USDT-perpetuals
    coins: tuple
    budget: float
    ai_provider: str
    model: str
    decision_interval_minutes: float
    stop_check_seconds: float
    risk: Risk

    @property
    def symbols(self):
        # Bybit noteert perpetuals als BTC/USDT:USDT; Kraken levert alleen spotkoersen.
        suffix = f":{self.quote}" if self.leverage > 1 and self.region != "kraken" else ""
        return [f"{coin}/{self.quote}{suffix}" for coin in self.coins]


def _build(cls, data, where):
    names = {f.name for f in fields(cls)}
    if set(data) != names:
        raise ConfigError(
            f"{where}: ontbrekend {sorted(names - set(data))}, onbekend {sorted(set(data) - names)}"
        )
    return cls(**data)


def _positive(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ConfigError(f"{name} moet een getal groter dan 0 zijn")


def parse_config(data):
    data = dict(data)
    risk = _build(Risk, data.get("risk", {}), "risk")
    config = _build(Config, {**data, "risk": risk, "coins": tuple(data.get("coins", ()))}, "config")

    if config.mode not in MODES:
        raise ConfigError(f"mode moet een van {MODES} zijn")
    if config.region not in REGIONS:
        raise ConfigError(f"region moet een van {tuple(REGIONS)} zijn")
    if config.ai_provider not in AI_PROVIDERS:
        raise ConfigError(f"ai_provider moet een van {AI_PROVIDERS} zijn")
    if config.region == "kraken" and config.mode != "paper":
        raise ConfigError("region kraken kan alleen met mode paper")
    if not config.coins or len(set(config.coins)) != len(config.coins):
        raise ConfigError("coins mag niet leeg zijn of dubbele munten bevatten")
    for name in ("budget", "leverage", "decision_interval_minutes", "stop_check_seconds"):
        _positive(name, getattr(config, name))
    for field in fields(Risk):
        value = getattr(risk, field.name)
        _positive(field.name, value)
        sized = field.name in ("max_order_pct", "max_position_pct", "max_total_exposure_pct")
        limit = 100 * config.leverage if sized else 100
        if field.name.endswith("_pct") and value > limit:
            raise ConfigError(f"{field.name} mag niet boven {limit:g} liggen")
    if config.leverage > 1:
        if config.mode != "paper":
            raise ConfigError("leverage boven 1 kan alleen met mode paper; echte hefboomorders zijn niet ingebouwd")
        if config.region == "eu" or config.quote != "USDT":
            raise ConfigError("leverage boven 1 vereist quote USDT en region global of kraken")
        if risk.stop_loss_pct >= 100 / config.leverage - MAINTENANCE_MARGIN * 100:
            raise ConfigError("stop_loss_pct ligt voorbij de liquidatieprijs; verlaag leverage of stop_loss_pct")
    elif config.leverage != 1:
        raise ConfigError("leverage moet 1 (spot) of hoger zijn")
    return config


def load_config(path):
    return parse_config(json.loads(Path(path).read_text(encoding="utf-8")))
