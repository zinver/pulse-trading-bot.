"""Main loop: keep market data fresh, scan every triangle, trade the best one if it passes risk."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from pathlib import Path

import aiohttp

from .binance import BinanceClient
from .config import Config
from .executor import LiveExecutor, PaperExecutor, TradeResult
from .market import OrderBookCache, SymbolInfo
from .risk import RiskManager
from .simfeed import SimFeed
from .triangular import Opportunity, build_triangles, scan

log = logging.getLogger("engine")
TRADE_LOG = Path("trades.jsonl")
HIST_LO, HIST_STEP, HIST_BINS = -100, 5, 26   # -100 bps .. +30 bps


def _histogram(opps: list[Opportunity]) -> list[int]:
    counts = [0] * HIST_BINS
    for o in opps:
        i = int((o.net_bps - HIST_LO) // HIST_STEP)
        counts[max(0, min(HIST_BINS - 1, i))] += 1
    return counts


class Engine:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.book = OrderBookCache()
        self.stop = asyncio.Event()
        self.symbols: dict[str, SymbolInfo] = {}
        self.triangles = []
        self.top: list[Opportunity] = []
        self.hist: list[int] = []   # how many routes fall in each net-profit bucket
        self.trades: deque[TradeResult] = deque(maxlen=200)
        self.started = time.time()
        self.scans = 0
        self.signals = 0            # opportunities that cleared min_profit_bps
        self.best_seen_bps = float("-inf")
        self.best_seen_route = ""
        self.status = "starting"
        self.paused = False
        self.cooldown: dict[str, float] = {}
        self.executor = None
        self.risk: RiskManager | None = None
        self.mode = "simulated market + paper" if cfg.simulate else ("LIVE" if cfg.is_live else "paper")

    async def run(self) -> None:
        async with aiohttp.ClientSession() as session:
            tasks = []
            if self.cfg.simulate:
                sim = SimFeed(self.book)
                syms = sim.symbols
                tasks.append(asyncio.create_task(sim.run(self.stop)))
                client = None
            else:
                # market data always comes from the real exchange; testnet only affects orders
                public = BinanceClient(session)
                self.status = "loading markets from Binance"
                syms = await public.load_symbols(self.cfg.home_asset, self.cfg.max_symbols,
                                                 self.cfg.min_quote_volume)
                tasks.append(asyncio.create_task(
                    public.stream_book_tickers([s.symbol for s in syms], self.book, self.stop)))
                client = BinanceClient(session, self.cfg.api_key, self.cfg.api_secret, self.cfg.testnet)

            self.symbols = {s.symbol: s for s in syms}
            self.triangles = build_triangles(syms, self.cfg.home_asset)
            log.info("watching %d markets, %d triangles", len(syms), len(self.triangles))

            if self.cfg.is_live:
                self.executor = LiveExecutor(self.cfg, client, self.symbols)
            else:
                self.executor = PaperExecutor(self.cfg, self.book, self.symbols)
            self.risk = RiskManager(self.cfg, await self.executor.equity())
            self.status = "running"
            try:
                await self._loop()
            finally:
                self.stop.set()
                for t in tasks:
                    t.cancel()

    async def _loop(self) -> None:
        while not self.stop.is_set():
            await asyncio.sleep(0.1)
            opps = scan(self.triangles, self.book, self.cfg.taker_fee, self.cfg.slippage_bps, self.cfg.stale_ms)
            self.scans += 1
            self.top = opps[:20]
            self.hist = _histogram(opps)
            if not opps:
                continue
            best = opps[0]
            if best.net_bps > self.best_seen_bps:
                self.best_seen_bps, self.best_seen_route = best.net_bps, best.triangle.name
            if best.net_bps < self.cfg.min_profit_bps or self.paused:
                continue
            if time.time() - self.cooldown.get(best.triangle.name, 0) < 2:
                continue
            self.signals += 1
            await self._try_trade(best)

    async def _try_trade(self, opp: Opportunity) -> None:
        equity = await self.executor.equity()
        ok, why = self.risk.allow(equity)
        if not ok:
            self.status = f"paused by risk: {why}"
            return
        self.status = "running"
        size = self.risk.trade_size(self.cfg.trade_size, await self.executor.available(), opp.max_size)
        if size < 10:
            return
        self.cooldown[opp.triangle.name] = time.time()
        result = await self.executor.execute(opp.triangle, size, opp.net_bps)
        self.risk.record(result.pnl)
        self.trades.appendleft(result)
        with TRADE_LOG.open("a") as f:
            f.write(json.dumps(result.to_dict()) + "\n")
        log.info("%s %s size=%.2f expected=%.1fbps realized=%.1fbps pnl=%.4f %s", result.mode, result.route,
                 size, result.expected_bps, result.realized_bps, result.pnl, result.note)

    async def state(self) -> dict:
        trades = list(self.trades)
        done = [t for t in trades if t.ok]
        equity = await self.executor.equity() if self.executor else 0.0
        now = time.time()
        fresh = sum(1 for q in self.book.quotes.values() if now - q.ts < self.cfg.stale_ms / 1000)
        return {
            "mode": self.mode,
            "status": "paused by you" if self.paused else self.status,
            "uptime_s": now - self.started,
            "markets": len(self.symbols),
            "markets_fresh": fresh,
            "triangles": len(self.triangles),
            "updates": self.book.updates,
            "scans": self.scans,
            "signals": self.signals,
            "equity": equity,
            "starting_balance": self.cfg.starting_balance if not self.cfg.is_live else None,
            "trade_count": len(trades),
            "win_count": sum(1 for t in trades if t.pnl > 0),
            "total_pnl": sum(t.pnl for t in trades),
            "avg_expected_bps": sum(t.expected_bps for t in done) / len(done) if done else 0,
            "avg_realized_bps": sum(t.realized_bps for t in done) / len(done) if done else 0,
            "best_seen_bps": self.best_seen_bps if self.best_seen_bps > float("-inf") else None,
            "best_seen_route": self.best_seen_route,
            "risk": self.risk.state() if self.risk else {},
            "config": {"fee_pct": self.cfg.taker_fee * 100, "slippage_bps": self.cfg.slippage_bps,
                       "min_profit_bps": self.cfg.min_profit_bps, "trade_size": self.cfg.trade_size,
                       "latency_ms": self.cfg.latency_ms, "max_trade_size": self.cfg.max_trade_size,
                       "daily_loss_limit_pct": self.cfg.daily_loss_limit_pct},
            "pairs": [[s.base, s.quote] for s in self.symbols.values()],
            "assets": sorted({a for s in self.symbols.values() for a in (s.base, s.quote)}),
            "hist": {"lo_bps": HIST_LO, "step_bps": HIST_STEP, "counts": self.hist},
            "top": [{"route": o.triangle.name, "symbols": [l.symbol for l in o.triangle.legs],
                     "gross_bps": o.gross_bps, "net_bps": o.net_bps, "max_size": o.max_size}
                    for o in self.top],
            "trades": [t.to_dict() for t in trades[:50]],
        }
