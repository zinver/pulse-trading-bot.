"""Candle (OHLC) history: real from Binance, or synthetic for offline testing."""
from __future__ import annotations

import math
import random

from .strategies import Candle

INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}


def _parse(rows: list[list]) -> list[Candle]:
    return [Candle(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])) for r in rows]


async def history(client, symbol: str, interval: str, bars: int) -> list[Candle]:
    """Fetch the last `bars` *closed* candles, 1000 at a time, oldest first."""
    out: list[Candle] = []
    end = None
    while len(out) < bars:
        rows = await client.klines(symbol, interval, min(1000, bars - len(out) + 1), end)
        if not rows:
            break
        chunk = _parse(rows)
        out = chunk + out
        end = chunk[0].t - 1
        if len(rows) < 2:
            break
    # the newest candle is still forming; drop it so we never act on an unfinished bar
    return out[:-1][-bars:] if out else out


def synthetic(bars: int, start: float = 100.0, seed: int | None = None, interval_ms: int = 900_000) -> list[Candle]:
    """Random prices with trending and choppy periods. For tests and the offline demo only."""
    rng = random.Random(seed)
    px, out, t = start, [], 1_700_000_000_000
    drift, vol, left = 0.0, 0.004, 0
    for _ in range(bars):
        if left <= 0:
            drift = rng.choice([0.0, 0.0, 0.0006, -0.0006, 0.0012, -0.001])
            vol = rng.uniform(0.002, 0.007)
            left = rng.randint(80, 400)
        left -= 1
        o = px
        c = o * math.exp(drift + rng.gauss(0, vol))
        h = max(o, c) * (1 + abs(rng.gauss(0, vol / 2)))
        lo = min(o, c) * (1 - abs(rng.gauss(0, vol / 2)))
        out.append(Candle(t, o, h, lo, c, rng.uniform(100, 1000)))
        px, t = c, t + interval_ms
    return out


class SimKlines:
    """Fake candle history that ends at the simulated market's current price, then keeps
    growing from live simulated prices. Candles are a few seconds long so the demo moves."""

    def __init__(self, book, interval_ms: int = 4000) -> None:
        self.book = book
        self.interval_ms = interval_ms
        self.data: dict[str, list[Candle]] = {}

    def _mid(self, symbol: str) -> float | None:
        q = self.book.get(symbol)
        return (q.bid + q.ask) / 2 if q else None

    def _seed(self, symbol: str, now_ms: int) -> list[Candle]:
        mid = self._mid(symbol) or 1.0
        raw = synthetic(5000, seed=sum(map(ord, symbol)), interval_ms=self.interval_ms)
        k = mid / raw[-1].c
        start = (now_ms // self.interval_ms - len(raw)) * self.interval_ms
        return [Candle(start + j * self.interval_ms, c.o * k, c.h * k, c.l * k, c.c * k, c.v)
                for j, c in enumerate(raw)]

    def tick(self) -> None:
        now = int(__import__("time").time() * 1000)
        bar_t = now // self.interval_ms * self.interval_ms
        for sym, cs in self.data.items():
            m = self._mid(sym)
            if m is None:
                continue
            last = cs[-1]
            if last.t == bar_t:
                cs[-1] = Candle(last.t, last.o, max(last.h, m), min(last.l, m), m, last.v)
            else:
                cs.append(Candle(bar_t, last.c, max(last.c, m), min(last.c, m), m, 1.0))
                if len(cs) > 6000:
                    del cs[:1000]

    async def klines(self, symbol: str, interval: str = "", limit: int = 1000, end_time: int | None = None):
        if symbol not in self.data:
            self.data[symbol] = self._seed(symbol, int(__import__("time").time() * 1000))
        cs = self.data[symbol]
        if end_time:
            cs = [c for c in cs if c.t <= end_time]
        return [[c.t, c.o, c.h, c.l, c.c, c.v] for c in cs[-limit:]]
