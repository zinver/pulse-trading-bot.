"""Directional strategies for spot (buy, then sell later; no shorting, no leverage).

Each strategy looks only at candles that have already closed, so a backtest can't
cheat by peeking at the future. The same code runs in backtests, paper and live.
"""
from __future__ import annotations

from dataclasses import dataclass

from .indicators import atr, ema, rsi, sma, stdev


@dataclass(frozen=True)
class Candle:
    t: int       # open time, ms
    o: float
    h: float
    l: float
    c: float
    v: float


class Strategy:
    name = "base"

    def __init__(self, **params) -> None:
        self.params = params

    def label(self) -> str:
        return f"{self.name}(" + ", ".join(f"{k}={v}" for k, v in self.params.items()) + ")"

    def indicators(self, cs: list[Candle]) -> dict:
        raise NotImplementedError

    def entry(self, ind: dict, i: int) -> bool:
        raise NotImplementedError

    def exit(self, ind: dict, i: int, entry_i: int) -> bool:
        raise NotImplementedError

    def stop(self, ind: dict, i: int, entry_price: float, peak: float) -> float:
        raise NotImplementedError

    def take_profit(self, ind: dict, i: int, entry_price: float) -> float | None:
        """Price at which to book profit. None = no fixed target (let the trailing stop work)."""
        tp = self.params.get("tp_atr")
        return entry_price + tp * (ind["atr"][i] or 0) if tp else None

    @property
    def warmup(self) -> int:
        return 210


class TrendFollow(Strategy):
    """Ride trends: buy when the fast average crosses above the slow one in an uptrend,
    exit on the opposite cross or when price falls a few ATRs below its peak (trailing stop)."""
    name = "trend"

    def indicators(self, cs):
        c = [x.c for x in cs]
        return {"c": c, "f": ema(c, self.params["fast"]), "s": ema(c, self.params["slow"]),
                "long": ema(c, 200), "atr": atr([x.h for x in cs], [x.l for x in cs], c, 14)}

    def entry(self, d, i):
        f, s, lg = d["f"], d["s"], d["long"]
        if None in (f[i], s[i], f[i - 1], s[i - 1], lg[i]):
            return False
        return f[i - 1] <= s[i - 1] and f[i] > s[i] and d["c"][i] > lg[i]

    def exit(self, d, i, entry_i):
        return d["f"][i] is not None and d["f"][i] < d["s"][i]

    def stop(self, d, i, entry_price, peak):
        return peak - self.params["atr_mult"] * (d["atr"][i] or 0)


class DipBuy(Strategy):
    """Buy sharp dips in an uptrend: RSI very low and price under the lower Bollinger band
    while the long-term average still points up. Sell on the bounce back to the middle band."""
    name = "dip"

    def indicators(self, cs):
        c = [x.c for x in cs]
        n, k = self.params["bb"], self.params["k"]
        mid, sd = sma(c, n), stdev(c, n)
        return {"c": c, "rsi": rsi(c, 14), "mid": mid,
                "low": [m - k * s if m is not None else None for m, s in zip(mid, sd)],
                "long": ema(c, 200), "atr": atr([x.h for x in cs], [x.l for x in cs], c, 14)}

    def entry(self, d, i):
        if None in (d["rsi"][i], d["low"][i], d["long"][i]):
            return False
        return d["rsi"][i] < self.params["rsi_lo"] and d["c"][i] < d["low"][i] and d["c"][i] > d["long"][i] * 0.97

    def exit(self, d, i, entry_i):
        return d["c"][i] >= d["mid"][i] or (d["rsi"][i] or 0) > 60 or i - entry_i > 48

    def stop(self, d, i, entry_price, peak):
        return entry_price - 2.5 * (d["atr"][i] or 0)


class Breakout(Strategy):
    """Classic channel breakout: buy when price closes above the highest high of the last N
    candles, exit when it closes below the lowest low of the last N/2 candles."""
    name = "breakout"

    def indicators(self, cs):
        n = self.params["n"]
        c, h, l = [x.c for x in cs], [x.h for x in cs], [x.l for x in cs]
        hi = [None] * len(cs)
        lo = [None] * len(cs)
        m = max(2, n // 2)
        for i in range(n, len(cs)):
            hi[i] = max(h[i - n:i])
        for i in range(m, len(cs)):
            lo[i] = min(l[i - m:i])
        return {"c": c, "hi": hi, "lo": lo, "long": ema(c, 200), "atr": atr(h, l, c, 14)}

    def entry(self, d, i):
        if None in (d["hi"][i], d["long"][i]):
            return False
        return d["c"][i] > d["hi"][i] and d["c"][i] > d["long"][i]

    def exit(self, d, i, entry_i):
        return d["lo"][i] is not None and d["c"][i] < d["lo"][i]

    def stop(self, d, i, entry_price, peak):
        return entry_price - 2 * (d["atr"][i] or 0)


class MacdMomentum(Strategy):
    """Momentum: MACD line crosses above its signal line while above zero and above the
    200 average. Exit when MACD crosses back down."""
    name = "macd"

    def indicators(self, cs):
        c = [x.c for x in cs]
        f, s = ema(c, 12), ema(c, 26)
        macd = [a - b if a is not None and b is not None else None for a, b in zip(f, s)]
        first = next(i for i, v in enumerate(macd) if v is not None) if any(v is not None for v in macd) else len(c)
        sig_part = ema([v for v in macd[first:]], 9)
        sig = [None] * first + sig_part
        return {"c": c, "m": macd, "s": sig, "long": ema(c, 200),
                "atr": atr([x.h for x in cs], [x.l for x in cs], c, 14)}

    def entry(self, d, i):
        m, s = d["m"], d["s"]
        if None in (m[i], s[i], m[i - 1], s[i - 1], d["long"][i]):
            return False
        return m[i - 1] <= s[i - 1] and m[i] > s[i] and m[i] > 0 and d["c"][i] > d["long"][i]

    def exit(self, d, i, entry_i):
        return d["s"][i] is not None and d["m"][i] < d["s"][i]

    def stop(self, d, i, entry_price, peak):
        return peak - self.params["atr_mult"] * (d["atr"][i] or 0)


class Supertrend(Strategy):
    """Supertrend: an ATR band that flips between support and resistance. Buy when price
    flips into an uptrend, sell when it flips down. The band itself is the trailing stop."""
    name = "supertrend"

    def indicators(self, cs):
        c, h, l = [x.c for x in cs], [x.h for x in cs], [x.l for x in cs]
        a = atr(h, l, c, self.params["n"])
        k = self.params["k"]
        up = [None] * len(cs)
        trend = [0] * len(cs)
        lower = upper = None
        for i in range(len(cs)):
            if a[i] is None:
                continue
            mid = (h[i] + l[i]) / 2
            bl, bu = mid - k * a[i], mid + k * a[i]
            lower = bl if lower is None or c[i - 1] < lower else max(bl, lower)
            upper = bu if upper is None or c[i - 1] > upper else min(bu, upper)
            prev = trend[i - 1] or 1
            trend[i] = 1 if c[i] > upper else -1 if c[i] < lower else prev
            up[i] = lower
        return {"c": c, "trend": trend, "band": up, "long": ema(c, 200), "atr": a}

    def entry(self, d, i):
        return d["trend"][i - 1] == -1 and d["trend"][i] == 1 and d["long"][i] is not None and d["c"][i] > d["long"][i]

    def exit(self, d, i, entry_i):
        return d["trend"][i] == -1

    def stop(self, d, i, entry_price, peak):
        return d["band"][i] or 0


class RsiTrend(Strategy):
    """Pullback in a trend: the 50 average is above the 200, and RSI dips under 45 then
    climbs back over 50. Fixed take-profit at a few ATRs, stop at 2 ATRs."""
    name = "rsi-trend"

    def indicators(self, cs):
        c = [x.c for x in cs]
        return {"c": c, "rsi": rsi(c, 14), "mid": ema(c, 50), "long": ema(c, 200),
                "atr": atr([x.h for x in cs], [x.l for x in cs], c, 14)}

    def entry(self, d, i):
        r = d["rsi"]
        if None in (r[i], r[i - 3], d["mid"][i], d["long"][i]):
            return False
        return d["mid"][i] > d["long"][i] and min(r[i - 3:i]) < 45 and r[i - 1] <= 50 < r[i]

    def exit(self, d, i, entry_i):
        return d["mid"][i] < d["long"][i] or i - entry_i > 96

    def stop(self, d, i, entry_price, peak):
        return entry_price - 2 * (d["atr"][i] or 0)


def candidates() -> list[Strategy]:
    """Parameter grid searched during strategy selection."""
    out: list[Strategy] = []
    for fast, slow in ((9, 21), (12, 26), (20, 50)):
        for m in (2.5, 3.5):
            out.append(TrendFollow(fast=fast, slow=slow, atr_mult=m))
    for lo in (25, 30):
        for k in (2.0, 2.5):
            out.append(DipBuy(rsi_lo=lo, bb=20, k=k))
    for n in (20, 55):
        out.append(Breakout(n=n))
        out.append(Breakout(n=n, tp_atr=4))
    for m in (3.0, 4.0):
        out.append(MacdMomentum(atr_mult=m))
    for n, k in ((10, 3.0), (14, 2.5)):
        out.append(Supertrend(n=n, k=k))
    for tp in (3, 5):
        out.append(RsiTrend(tp_atr=tp))
    return out


def by_label(label: str) -> Strategy:
    for s in candidates():
        if s.label() == label:
            return s
    raise KeyError(label)
