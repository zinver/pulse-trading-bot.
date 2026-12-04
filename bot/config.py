"""All settings come from environment variables (or a .env file).

Never put API keys in code or in chat. Put them in .env on your own computer.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if value[:1] in ('"', "'") and value[0] in value[1:]:
            value = value[1:value.index(value[0], 1)]       # quoted: keep everything inside
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()  # drop "  # comment"
        os.environ.setdefault(key.strip(), value)


def _bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


@dataclass
class Config:
    # --- mode ---
    simulate: bool = False            # True = fake offline market (for demo/testing)
    live_trading: bool = False        # True = real orders. Paper trading otherwise.
    risk_ack: bool = False            # must ALSO be true for live trading
    testnet: bool = True              # live orders go to testnet.binance.vision unless false
    api_key: str = ""
    api_secret: str = ""

    # --- market scan ---
    home_asset: str = "USDT"          # every triangle starts and ends here
    max_symbols: int = 300            # how many pairs to stream (by 24h volume)
    min_quote_volume: float = 2_000_000  # skip illiquid pairs (24h volume in USDT)
    stale_ms: int = 1500              # ignore quotes older than this

    # --- costs (be pessimistic) ---
    taker_fee: float = 0.001          # 0.10% per leg. 0.075% if you pay fees in BNB
    slippage_bps: float = 2.0         # extra cost per leg, in basis points (0.01%)
    latency_ms: int = 150             # paper mode: fill against the book this much later

    # --- strategy ---
    min_profit_bps: float = 5.0       # only trade if net expected profit >= this
    trade_size: float = 50.0          # home-asset amount per triangle attempt

    # --- risk ---
    starting_balance: float = 1000.0  # paper mode balance
    max_trade_size: float = 100.0     # hard cap per trade
    daily_loss_limit_pct: float = 3.0 # stop trading for the day after losing this %
    max_trades_per_min: int = 10
    max_consecutive_losses: int = 5

    # --- which engines run ---
    arbitrage: bool = True            # triangular arbitrage scanner
    directional: bool = True          # trend / dip / breakout strategies picked by backtest
    news: bool = True                 # read crypto news and block buys on bad news

    # --- directional strategies ---
    interval: str = "15m"             # candle size
    history_days: float = 60          # backtest window
    select_coins: int = 15            # most traded USDT coins to test
    reselect_hours: float = 24        # re-run the backtests this often
    position_pct: float = 10          # % of balance per position
    max_position: float = 200         # hard cap per position (home asset)
    max_positions: int = 5
    stop_loss_pct: float = 3          # max loss per trade, % (strategy stops can be tighter)
    take_profit_pct: float = 0        # fixed take-profit per trade, %; 0 = let the strategy decide

    # --- whole-account targets ---
    profit_target_pct: float = 0      # sell everything and stop once total profit reaches this %; 0 = off
    max_total_loss_pct: float = 10    # sell everything and stop once total loss reaches this %

    # --- web ---
    host: str = "127.0.0.1"
    port: int = 8080

    extra: dict = field(default_factory=dict)

    @property
    def is_live(self) -> bool:
        return self.live_trading and self.risk_ack and not self.simulate

    @classmethod
    def from_env(cls, env_file: str | Path = ".env") -> "Config":
        _load_dotenv(Path(env_file))
        c = cls(
            simulate=_bool("SIMULATE", False),
            live_trading=_bool("LIVE_TRADING", False),
            risk_ack=os.environ.get("I_UNDERSTAND_THE_RISK", "").strip().lower() == "yes",
            testnet=_bool("BINANCE_TESTNET", True),
            api_key=os.environ.get("BINANCE_API_KEY", ""),
            api_secret=os.environ.get("BINANCE_API_SECRET", ""),
            home_asset=os.environ.get("HOME_ASSET", "USDT").upper(),
            max_symbols=_int("MAX_SYMBOLS", 300),
            min_quote_volume=_float("MIN_QUOTE_VOLUME", 2_000_000),
            stale_ms=_int("STALE_MS", 1500),
            taker_fee=_float("TAKER_FEE", 0.001),
            slippage_bps=_float("SLIPPAGE_BPS", 2.0),
            latency_ms=_int("LATENCY_MS", 150),
            min_profit_bps=_float("MIN_PROFIT_BPS", 5.0),
            trade_size=_float("TRADE_SIZE", 50.0),
            starting_balance=_float("STARTING_BALANCE", 1000.0),
            max_trade_size=_float("MAX_TRADE_SIZE", 100.0),
            daily_loss_limit_pct=_float("DAILY_LOSS_LIMIT_PCT", 3.0),
            max_trades_per_min=_int("MAX_TRADES_PER_MIN", 10),
            max_consecutive_losses=_int("MAX_CONSECUTIVE_LOSSES", 5),
            arbitrage=_bool("ARBITRAGE", True),
            directional=_bool("DIRECTIONAL", True),
            news=_bool("NEWS", True),
            interval=os.environ.get("INTERVAL", "15m"),
            history_days=_float("HISTORY_DAYS", 60),
            select_coins=_int("SELECT_COINS", 15),
            reselect_hours=_float("RESELECT_HOURS", 24),
            position_pct=_float("POSITION_PCT", 10),
            max_position=_float("MAX_POSITION", 200),
            max_positions=_int("MAX_POSITIONS", 5),
            stop_loss_pct=_float("STOP_LOSS_PCT", 3),
            take_profit_pct=_float("TAKE_PROFIT_PCT", 0),
            profit_target_pct=_float("PROFIT_TARGET_PCT", 0),
            max_total_loss_pct=_float("MAX_TOTAL_LOSS_PCT", 10),
            host=os.environ.get("HOST", "127.0.0.1"),
            port=_int("PORT", 8080),
        )
        from .candles import INTERVAL_MS
        if c.interval not in INTERVAL_MS:
            raise SystemExit(f"INTERVAL must be one of {', '.join(INTERVAL_MS)}")
        if c.live_trading and not c.risk_ack:
            print("LIVE_TRADING=true but I_UNDERSTAND_THE_RISK is not 'yes'. Staying in PAPER mode.")
        if c.is_live and not (c.api_key and c.api_secret):
            raise SystemExit("Live trading needs BINANCE_API_KEY and BINANCE_API_SECRET in .env")
        return c
