"""Order execution. PaperExecutor simulates fills; LiveExecutor sends real market orders."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from .binance import BinanceClient
from .config import Config
from .market import OrderBookCache, SymbolInfo
from .triangular import Leg, Triangle

log = logging.getLogger("exec")


@dataclass
class TradeResult:
    ts: float
    route: str
    mode: str
    start: float
    end: float
    expected_bps: float
    ok: bool
    note: str = ""
    fills: list[dict] = field(default_factory=list)

    @property
    def pnl(self) -> float:
        return self.end - self.start

    @property
    def realized_bps(self) -> float:
        return (self.end / self.start - 1) * 10_000 if self.start else 0.0

    def to_dict(self) -> dict:
        return {"ts": self.ts, "route": self.route, "mode": self.mode, "start": self.start,
                "end": self.end, "pnl": self.pnl, "expected_bps": self.expected_bps,
                "realized_bps": self.realized_bps, "ok": self.ok, "note": self.note, "fills": self.fills}


class PaperExecutor:
    """Fills against the order book *after* a simulated delay, so you see what really
    happens when prices move between spotting a gap and trading it."""

    mode = "paper"

    def __init__(self, cfg: Config, book: OrderBookCache, symbols: dict[str, SymbolInfo]) -> None:
        self.cfg = cfg
        self.book = book
        self.symbols = symbols
        self.balance = cfg.starting_balance

    async def equity(self) -> float:
        return self.balance

    async def available(self) -> float:
        return self.balance

    async def execute(self, tri: Triangle, size: float, expected_bps: float) -> TradeResult:
        await asyncio.sleep(self.cfg.latency_ms / 1000)
        cost = (1 - self.cfg.taker_fee) * (1 - self.cfg.slippage_bps / 10_000)
        amount = size
        fills = []
        dust = 0.0
        for i, leg in enumerate(tri.legs):
            q = self.book.get(leg.symbol)
            info = self.symbols[leg.symbol]
            if q is None:
                return self._abort(tri, size, leg, amount, i, expected_bps, fills, "no quote")
            if leg.side == "BUY":
                price, top = q.ask, q.ask_qty
                qty = info.round_qty(amount / price)
                leftover = amount - qty * price
                if qty * price < info.min_notional or qty < info.min_qty:
                    return self._abort(tri, size, leg, amount, i, expected_bps, fills)
                extra = 1.0 if qty <= top else (1 - 0.001)  # past top of book: assume 0.1% worse
                out = qty * cost * extra
            else:
                price, top = q.bid, q.bid_qty
                qty = info.round_qty(amount)
                leftover = amount - qty
                if qty * price < info.min_notional or qty < info.min_qty:
                    return self._abort(tri, size, leg, amount, i, expected_bps, fills)
                extra = 1.0 if qty <= top else (1 - 0.001)
                out = qty * price * cost * extra
            fills.append({"symbol": leg.symbol, "side": leg.side, "price": price, "qty": qty})
            dust += self._home_value(leg.src, leftover)  # lot-size leftovers stay in the account
            amount = out
        return self._finish(tri, size, amount + dust, expected_bps, True, "", fills)

    def _home_value(self, asset: str, qty: float) -> float:
        if qty <= 0:
            return 0.0
        if asset == self.cfg.home_asset:
            return qty
        q = self.book.get(f"{asset}{self.cfg.home_asset}")
        return qty * q.bid if q else 0.0

    def _abort(self, tri, size, leg, amount, i, exp, fills, why="below exchange minimum") -> TradeResult:
        """A leg could not trade. Sell what we hold back to the home asset at the current bid."""
        note = f"{leg.symbol} {why}; unwound"
        if i == 0:
            return self._finish(tri, size, size, exp, False, f"{leg.symbol} {why}; skipped", fills)
        home = self.cfg.home_asset
        q = self.book.get(f"{leg.src}{home}")
        end = amount * q.bid * (1 - self.cfg.taker_fee) * (1 - self.cfg.slippage_bps / 10_000) if q else 0.0
        if not q:
            note = f"{leg.symbol} {why}; stuck holding {leg.src} (counted as loss)"
        return self._finish(tri, size, end, exp, False, note, fills)

    def _finish(self, tri, start, end, exp, ok, note, fills) -> TradeResult:
        self.balance += end - start
        return TradeResult(time.time(), tri.name, self.mode, start, end, exp, ok, note, fills)


class LiveExecutor:
    """Real market orders, one leg after another. Each leg can move against you while the
    previous one fills (leg risk). If a leg fails the bot tries to sell back to the home asset."""

    mode = "live"

    def __init__(self, cfg: Config, client: BinanceClient, symbols: dict[str, SymbolInfo]) -> None:
        self.cfg = cfg
        self.client = client
        self.symbols = symbols
        self._bal_cache: tuple[float, dict] = (0.0, {})

    async def _balances(self) -> dict[str, float]:
        if time.time() - self._bal_cache[0] > 10:
            self._bal_cache = (time.time(), await self.client.account_balances())
        return self._bal_cache[1]

    async def equity(self) -> float:
        return (await self._balances()).get(self.cfg.home_asset, 0.0)

    async def available(self) -> float:
        return await self.equity()

    async def _leg(self, leg: Leg, amount: float) -> tuple[float, dict]:
        info = self.symbols[leg.symbol]
        if leg.side == "BUY":
            r = await self.client.market_order(leg.symbol, "BUY", quote_qty=amount)
            got = float(r["executedQty"])
            fee_in_dst = sum(float(f["commission"]) for f in r.get("fills", []) if f["commissionAsset"] == leg.dst)
        else:
            r = await self.client.market_order(leg.symbol, "SELL", quantity=info.round_qty(amount))
            got = float(r["cummulativeQuoteQty"])
            fee_in_dst = sum(float(f["commission"]) for f in r.get("fills", []) if f["commissionAsset"] == leg.dst)
        avg = float(r["cummulativeQuoteQty"]) / float(r["executedQty"]) if float(r["executedQty"]) else 0
        return got - fee_in_dst, {"symbol": leg.symbol, "side": leg.side, "price": avg,
                                  "qty": float(r["executedQty"]), "order_id": r.get("orderId")}

    async def _unwind(self, asset: str, amount: float) -> float:
        sym = f"{asset}{self.cfg.home_asset}"
        if sym not in self.symbols:
            log.error("cannot unwind %s %s: no %s pair. Sell it manually.", amount, asset, sym)
            return 0.0
        got, _ = await self._leg(Leg(sym, "SELL", asset, self.cfg.home_asset), amount)
        return got

    async def execute(self, tri: Triangle, size: float, expected_bps: float) -> TradeResult:
        self._bal_cache = (0.0, {})
        amount, fills = size, []
        for leg in tri.legs:
            try:
                amount, fill = await self._leg(leg, amount)
                fills.append(fill)
            except Exception as e:
                log.error("leg %s failed: %s", leg.symbol, e)
                end = 0.0
                if leg.src != self.cfg.home_asset:
                    try:
                        end = await self._unwind(leg.src, amount)
                    except Exception as e2:
                        log.error("unwind failed: %s", e2)
                else:
                    end = size
                return TradeResult(time.time(), tri.name, self.mode, size, end, expected_bps, False,
                                   f"leg {leg.symbol} failed: {e}", fills)
        return TradeResult(time.time(), tri.name, self.mode, size, amount, expected_bps, True, "", fills)
