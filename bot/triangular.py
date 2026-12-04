"""Triangular arbitrage: HOME -> A -> B -> HOME through three spot pairs.

Example: USDT -> BTC (buy BTCUSDT) -> ETH (buy ETHBTC) -> USDT (sell ETHUSDT).
If the three prices are slightly out of line you end with more USDT than you started.
Every leg pays the taker fee plus slippage, so the gap must beat ~0.3% just to break even
at default Binance fees. That is why real opportunities are rare and small.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .market import OrderBookCache, SymbolInfo


@dataclass(frozen=True)
class Leg:
    symbol: str
    side: str        # "BUY" (spend quote, get base) or "SELL" (spend base, get quote)
    src: str
    dst: str


@dataclass(frozen=True)
class Triangle:
    legs: tuple[Leg, Leg, Leg]

    @property
    def name(self) -> str:
        return " → ".join([self.legs[0].src] + [l.dst for l in self.legs])


@dataclass
class Opportunity:
    triangle: Triangle
    gross_bps: float          # before fees/slippage
    net_bps: float            # after fees and slippage
    max_size: float           # max start amount the top of book can absorb (home asset)
    prices: list[float] = field(default_factory=list)


def build_triangles(symbols: list[SymbolInfo], home: str) -> list[Triangle]:
    # edges[asset] = list of (Leg) leaving that asset
    edges: dict[str, list[Leg]] = {}
    for s in symbols:
        edges.setdefault(s.quote, []).append(Leg(s.symbol, "BUY", s.quote, s.base))
        edges.setdefault(s.base, []).append(Leg(s.symbol, "SELL", s.base, s.quote))

    tris: list[Triangle] = []
    for l1 in edges.get(home, []):
        a = l1.dst
        for l2 in edges.get(a, []):
            b = l2.dst
            if b in (home, a) or l2.symbol == l1.symbol:
                continue
            for l3 in edges.get(b, []):
                if l3.dst == home and l3.symbol not in (l1.symbol, l2.symbol):
                    tris.append(Triangle((l1, l2, l3)))
    return tris


def leg_rate(leg: Leg, bid: float, ask: float) -> float:
    """Units of dst received per unit of src, before fees."""
    return 1.0 / ask if leg.side == "BUY" else bid


def evaluate(tri: Triangle, book: OrderBookCache, fee: float, slippage_bps: float,
             stale_ms: int | None) -> Opportunity | None:
    amount = 1.0          # start with 1 unit of home asset
    gross = 1.0
    max_size = float("inf")
    prices = []
    cost = (1 - fee) * (1 - slippage_bps / 10_000)
    for leg in tri.legs:
        q = book.get(leg.symbol, stale_ms)
        if q is None:
            return None
        r = leg_rate(leg, q.bid, q.ask)
        # how much src this leg can take at the top of book, converted to home-asset units
        src_capacity = q.ask_qty * q.ask if leg.side == "BUY" else q.bid_qty
        max_size = min(max_size, src_capacity / amount)
        prices.append(q.ask if leg.side == "BUY" else q.bid)
        amount *= r * cost
        gross *= r
    return Opportunity(tri, (gross - 1) * 10_000, (amount - 1) * 10_000, max_size, prices)


def scan(triangles: list[Triangle], book: OrderBookCache, fee: float, slippage_bps: float,
         stale_ms: int | None) -> list[Opportunity]:
    out = []
    for t in triangles:
        o = evaluate(t, book, fee, slippage_bps, stale_ms)
        if o is not None:
            out.append(o)
    out.sort(key=lambda o: -o.net_bps)
    return out
