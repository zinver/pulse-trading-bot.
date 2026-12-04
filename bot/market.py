"""Shared market data types: symbol rules and the live top-of-book."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class SymbolInfo:
    symbol: str          # e.g. "ETHBTC"
    base: str            # "ETH"
    quote: str           # "BTC"
    step_size: float     # LOT_SIZE step for base quantity
    min_qty: float
    min_notional: float  # minimum order value in quote asset

    def round_qty(self, qty: float) -> float:
        if self.step_size <= 0:
            return qty
        steps = math.floor(qty / self.step_size + 1e-9)
        return round(steps * self.step_size, 12)


@dataclass
class Quote:
    bid: float
    bid_qty: float
    ask: float
    ask_qty: float
    ts: float  # local receive time, seconds


class OrderBookCache:
    """Best bid/ask per symbol, updated from the websocket feed."""

    def __init__(self) -> None:
        self.quotes: dict[str, Quote] = {}
        self.updates = 0

    def update(self, symbol: str, bid: float, bid_qty: float, ask: float, ask_qty: float) -> None:
        self.quotes[symbol] = Quote(bid, bid_qty, ask, ask_qty, time.time())
        self.updates += 1

    def get(self, symbol: str, max_age_ms: int | None = None) -> Quote | None:
        q = self.quotes.get(symbol)
        if q is None or q.bid <= 0 or q.ask <= 0:
            return None
        if max_age_ms is not None and (time.time() - q.ts) * 1000 > max_age_ms:
            return None
        return q
