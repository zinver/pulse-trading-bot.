"""Test a strategy on past candles, with fees and slippage, without peeking at the future.

Rules: a signal seen at the close of a candle is traded at the *next* candle's open.
Stops are checked against each candle's low; if the price gaps below the stop we
assume the worse open price. All money stays in one coin at a time (spot, no leverage).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .strategies import Candle, Strategy, candidates


@dataclass
class Result:
    strategy: str
    trades: int
    wins: int
    return_pct: float
    max_drawdown_pct: float
    profit_factor: float
    buy_hold_pct: float
    exposure_pct: float
    trade_returns: list[float] = field(default_factory=list)

    @property
    def win_rate(self) -> float:
        return self.wins / self.trades * 100 if self.trades else 0.0

    def to_dict(self) -> dict:
        return {"strategy": self.strategy, "trades": self.trades, "win_rate": self.win_rate,
                "return_pct": self.return_pct, "max_drawdown_pct": self.max_drawdown_pct,
                "profit_factor": self.profit_factor, "buy_hold_pct": self.buy_hold_pct,
                "exposure_pct": self.exposure_pct}


def run(strategy: Strategy, cs: list[Candle], fee: float = 0.001, slippage_bps: float = 2.0,
        start: int | None = None, end: int | None = None) -> Result:
    """Backtest on cs[start:end]. Indicators use the full history before `start` as warm-up."""
    ind = strategy.indicators(cs)
    start = max(start or 0, strategy.warmup)
    end = min(end or len(cs), len(cs))
    slip = slippage_bps / 10_000
    equity, peak_eq, max_dd = 1.0, 1.0, 0.0
    in_pos, entry_px, entry_i, peak, stop, target = False, 0.0, 0, 0.0, 0.0, None
    pending: str | None = None
    rets: list[float] = []
    bars_in = 0

    def close_trade(px: float) -> None:
        nonlocal equity, in_pos
        r = (px * (1 - slip) * (1 - fee)) / (entry_px * (1 + slip) / (1 - fee)) - 1
        equity *= 1 + r
        rets.append(r)
        in_pos = False

    for i in range(start, end):
        c = cs[i]
        # 1) act on the signal from the previous close, at this candle's open
        if pending == "buy" and not in_pos:
            in_pos, entry_px, entry_i, peak = True, c.o, i, c.o
            stop = strategy.stop(ind, i - 1, entry_px, peak)
            target = strategy.take_profit(ind, i - 1, entry_px)
        elif pending == "sell" and in_pos:
            close_trade(c.o)
        pending = None
        # 2) stop-loss / take-profit inside this candle (if both are hit, assume the stop came first)
        if in_pos and c.l <= stop:
            close_trade(min(stop, c.o))
        elif in_pos and target is not None and c.h >= target:
            close_trade(max(target, c.o))
        # 3) at the close, update trailing stop and decide what to do next candle
        if in_pos:
            bars_in += 1
            peak = max(peak, c.c)
            stop = max(stop, strategy.stop(ind, i, entry_px, peak))
            if strategy.exit(ind, i, entry_i):
                pending = "sell"
        elif strategy.entry(ind, i) and i < end - 1:
            pending = "buy"
        mark = equity * (c.c / entry_px if in_pos else 1)
        peak_eq = max(peak_eq, mark)
        max_dd = max(max_dd, 1 - mark / peak_eq)
    if in_pos:
        close_trade(cs[end - 1].c)

    gains = sum(r for r in rets if r > 0)
    losses = -sum(r for r in rets if r < 0)
    span = end - start
    return Result(strategy.label(), len(rets), sum(1 for r in rets if r > 0), (equity - 1) * 100, max_dd * 100,
                  gains / losses if losses else (float("inf") if gains else 0.0),
                  (cs[end - 1].c / cs[start].c - 1) * 100 if span > 0 else 0.0,
                  bars_in / span * 100 if span > 0 else 0.0, rets)


@dataclass
class Selection:
    symbol: str
    chosen: str | None       # strategy label, or None if nothing passed
    train: Result | None
    test: Result | None
    reason: str

    def to_dict(self) -> dict:
        return {"symbol": self.symbol, "chosen": self.chosen, "reason": self.reason,
                "train": self.train.to_dict() if self.train else None,
                "test": self.test.to_dict() if self.test else None}


def select(symbol: str, cs: list[Candle], fee: float = 0.001, slippage_bps: float = 2.0,
           train_frac: float = 0.7, min_trades: int = 6) -> Selection:
    """Walk-forward selection: tune on the first 70% of history, then check the winner on the
    last 30%, which it has never seen. Only strategies that also make money there are used."""
    if len(cs) < 600:
        return Selection(symbol, None, None, None, "not enough history")
    split = int(len(cs) * train_frac)
    best: Result | None = None
    best_s: Strategy | None = None
    for s in candidates():
        r = run(s, cs, fee, slippage_bps, 0, split)
        if r.trades < min_trades:
            continue
        score = r.return_pct - 0.5 * r.max_drawdown_pct
        if best is None or score > best.return_pct - 0.5 * best.max_drawdown_pct:
            best, best_s = r, s
    if best_s is None:
        return Selection(symbol, None, None, None, "no strategy traded enough in training")
    test = run(best_s, cs, fee, slippage_bps, split, len(cs))
    if best.return_pct <= 0:
        return Selection(symbol, None, best, test, "best strategy lost money in training")
    if test.trades < 2:
        return Selection(symbol, None, best, test, "too few trades on unseen data")
    if test.return_pct <= 0 or test.profit_factor < 1.1:
        return Selection(symbol, None, best, test, "failed on unseen data")
    return Selection(symbol, best_s.label(), best, test, "passed on unseen data")
