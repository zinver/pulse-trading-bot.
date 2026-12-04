"""Risk limits. The bot asks `allow()` before every trade."""
from __future__ import annotations

import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from .config import Config

KILL_FILE = Path("STOP")  # create a file named STOP next to main.py to halt trading instantly


class RiskManager:
    def __init__(self, cfg: Config, start_equity: float) -> None:
        self.cfg = cfg
        self.day = self._today()
        self.day_start_equity = start_equity
        self.day_pnl = 0.0
        self.recent: deque[float] = deque()
        self.consecutive_losses = 0
        self.halted_reason: str | None = None

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _roll_day(self, equity: float) -> None:
        if self._today() != self.day:
            self.day = self._today()
            self.day_start_equity = equity
            self.day_pnl = 0.0
            self.consecutive_losses = 0
            if self.halted_reason and self.halted_reason.startswith("daily"):
                self.halted_reason = None

    def trade_size(self, wanted: float, available: float, book_capacity: float) -> float:
        return max(0.0, min(wanted, self.cfg.max_trade_size, available, book_capacity * 0.8))

    def allow(self, equity: float) -> tuple[bool, str]:
        self._roll_day(equity)
        if KILL_FILE.exists():
            return False, "STOP file present"
        if self.halted_reason:
            return False, self.halted_reason
        limit = self.day_start_equity * self.cfg.daily_loss_limit_pct / 100
        if self.day_pnl <= -limit:
            self.halted_reason = f"daily loss limit hit ({self.day_pnl:.2f})"
            return False, self.halted_reason
        if self.consecutive_losses >= self.cfg.max_consecutive_losses:
            self.halted_reason = f"{self.consecutive_losses} losses in a row"
            return False, self.halted_reason
        now = time.time()
        while self.recent and now - self.recent[0] > 60:
            self.recent.popleft()
        if len(self.recent) >= self.cfg.max_trades_per_min:
            return False, "trade rate limit"
        return True, "ok"

    def record(self, pnl: float) -> None:
        self.recent.append(time.time())
        self.day_pnl += pnl
        self.consecutive_losses = self.consecutive_losses + 1 if pnl < 0 else 0

    def resume(self) -> None:
        self.halted_reason = None
        self.consecutive_losses = 0

    def state(self) -> dict:
        return {
            "day": self.day,
            "day_pnl": self.day_pnl,
            "daily_loss_limit": self.day_start_equity * self.cfg.daily_loss_limit_pct / 100,
            "consecutive_losses": self.consecutive_losses,
            "halted": self.halted_reason,
            "kill_file": KILL_FILE.exists(),
        }
