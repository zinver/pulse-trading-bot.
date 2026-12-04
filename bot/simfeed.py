"""Offline fake market for testing the bot without Binance (SIMULATE=true).

Prices follow a random walk and stay consistent across pairs, with a normal spread.
Now and then one cross pair is knocked out of line for a moment, like a real
mispricing, and then snaps back. Results here say nothing about real profits.
"""
from __future__ import annotations

import asyncio
import math
import random

from .market import OrderBookCache, SymbolInfo

ASSETS = {
    "BTC": 95000, "ETH": 3400, "BNB": 650, "SOL": 210, "XRP": 1.2, "ADA": 0.9, "DOGE": 0.32,
    "TRX": 0.21, "LINK": 21, "AVAX": 38, "DOT": 7.5, "LTC": 105, "BCH": 480, "UNI": 12,
    "ATOM": 8.4, "NEAR": 5.6, "APT": 11, "ARB": 0.85, "OP": 2.1, "FIL": 5.2, "INJ": 26,
    "SUI": 3.9, "PEPE": 0.000018, "SHIB": 0.000022, "XLM": 0.38, "ETC": 28, "AAVE": 290,
}
CROSS_QUOTES = ["BTC", "ETH", "BNB"]


def _step(price: float) -> float:
    # rough LOT_SIZE: one step is worth about $0.1 to $1, like Binance
    return min(1.0, 10 ** math.floor(math.log10(1 / price)))


def make_symbols() -> list[SymbolInfo]:
    out = []
    for a, px in ASSETS.items():
        out.append(SymbolInfo(f"{a}USDT", a, "USDT", _step(px), _step(px), 5.0))
        for q in CROSS_QUOTES:
            if a in CROSS_QUOTES and CROSS_QUOTES.index(q) >= CROSS_QUOTES.index(a):
                continue  # gives ETHBTC, BNBBTC, BNBETH
            if ASSETS[a] < 0.001 and q != "BNB":
                continue  # meme coins only vs BNB, like a thin market
            out.append(SymbolInfo(f"{a}{q}", a, q, _step(px), _step(px), 0.0001))
    return out


class SimFeed:
    def __init__(self, book: OrderBookCache, seed: int | None = None) -> None:
        self.book = book
        self.rng = random.Random(seed)
        self.px = dict(ASSETS)
        self.px["USDT"] = 1.0
        self.symbols = make_symbols()
        self.shock: dict[str, tuple[float, int]] = {}  # symbol -> (bps offset, ticks left)

    def _publish(self) -> None:
        for s in self.symbols:
            fair = self.px[s.base] / self.px[s.quote]
            spread_bps = self.rng.uniform(1, 4) if s.quote == "USDT" else self.rng.uniform(3, 12)
            off = 0.0
            if s.symbol in self.shock:
                bps, left = self.shock[s.symbol]
                off = bps
                self.shock[s.symbol] = (bps * 0.7, left - 1)  # gap closes quickly
                if left <= 1:
                    del self.shock[s.symbol]
            mid = fair * (1 + off / 10_000)
            half = mid * spread_bps / 20_000
            usd = self.px[s.base]
            self.book.update(s.symbol, mid - half, self.rng.uniform(50, 3000) / usd,
                             mid + half, self.rng.uniform(50, 3000) / usd)

    async def run(self, stop: asyncio.Event, tick_s: float = 0.1) -> None:
        crosses = [s.symbol for s in self.symbols if s.quote != "USDT"]
        while not stop.is_set():
            for a in ASSETS:
                self.px[a] *= math.exp(self.rng.gauss(0, 0.00015))
            if self.rng.random() < 0.04:
                sym = self.rng.choice(crosses)
                self.shock[sym] = (self.rng.choice([-1, 1]) * self.rng.uniform(10, 70), self.rng.randint(2, 8))
            self._publish()
            await asyncio.sleep(tick_s)
