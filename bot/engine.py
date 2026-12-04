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
from .candles import SimKlines
from .directional import Directional
from .news import NewsFilter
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
        self.news = NewsFilter(enabled=cfg.news and not cfg.simulate)
        self.dir: Directional | None = None
        self.start_equity: float | None = None
        self.initial_equity: float | None = None
        self.halted: str | None = None   # set when the profit target or total loss limit is hit
        self.mode = "simulated market + paper" if cfg.simulate else ("LIVE" if cfg.is_live else "paper")

    async def run(self) -> None:
        async with aiohttp.ClientSession() as session:
            tasks = []
            if self.cfg.simulate:
                sim = SimFeed(self.book)
                syms = sim.symbols
                tasks.append(asyncio.create_task(sim.run(self.stop)))
                client = None
                data = SimKlines(self.book, interval_ms=4000)

                async def tick_candles():
                    while not self.stop.is_set():
                        data.tick()
                        await asyncio.sleep(0.5)
                tasks.append(asyncio.create_task(tick_candles()))
            else:
                # market data always comes from the real exchange; testnet only affects orders
                public = BinanceClient(session)
                while True:
                    self.status = "loading markets from Binance"
                    try:
                        syms = await public.load_symbols(self.cfg.home_asset, self.cfg.max_symbols,
                                                         self.cfg.min_quote_volume)
                        break
                    except Exception as e:
                        self.status = "cannot reach Binance, retrying in 15s (see terminal)"
                        log.error("%s", e)
                        await asyncio.sleep(15)
                tasks.append(asyncio.create_task(
                    public.stream_book_tickers([s.symbol for s in syms], self.book, self.stop)))
                client = BinanceClient(session, self.cfg.api_key, self.cfg.api_secret, self.cfg.testnet)
                data = public

            self.symbols = {s.symbol: s for s in syms}
            self.triangles = build_triangles(syms, self.cfg.home_asset)
            log.info("watching %d markets, %d triangles", len(syms), len(self.triangles))

            if self.cfg.is_live:
                self.executor = LiveExecutor(self.cfg, client, self.symbols)
            else:
                self.executor = PaperExecutor(self.cfg, self.book, self.symbols)
            self.risk = RiskManager(self.cfg, await self.executor.equity())       # strategies
            self.arb_risk = RiskManager(self.cfg, await self.executor.equity())   # arbitrage, tracked separately
            self.start_equity = self.initial_equity = await self.executor.equity()
            tasks.append(asyncio.create_task(self.news.run(session, self.stop)))
            if self.cfg.directional:
                self.dir = Directional(self.cfg, data, self.book, self.symbols, self.executor, self.risk, self.news,
                                       live_client=client, interval_ms=4000 if self.cfg.simulate else None)
                tasks.append(asyncio.create_task(self.dir.run(self.stop, lambda: self.paused or bool(self.halted))))
            self.status = "running"
            try:
                await self._loop()
            finally:
                self.stop.set()
                for t in tasks:
                    t.cancel()

    async def total_equity(self) -> float:
        return await self.executor.equity() + (self.dir.positions_value() if self.dir else 0.0)

    async def _check_targets(self) -> None:
        if self.halted or not self.start_equity:
            return
        eq = await self.total_equity()
        change = (eq / self.start_equity - 1) * 100
        why = None
        if self.cfg.profit_target_pct > 0 and change >= self.cfg.profit_target_pct:
            why = f"profit target reached ({change:+.2f}%). Sold everything and stopped."
        elif self.cfg.max_total_loss_pct > 0 and change <= -self.cfg.max_total_loss_pct:
            why = f"total loss limit hit ({change:+.2f}%). Sold everything and stopped."
        if why:
            self.halted = why
            log.warning(why)
            if self.dir:
                self.dir.enabled = False
                await self.dir.sell_all("profit target" if change > 0 else "total loss limit")

    def resume(self) -> None:
        """Resume after a pause. After a target/limit stop, the new baseline is today's balance."""
        self.paused = False
        if self.halted:
            self.halted = None
            self.start_equity = None
            if self.dir:
                self.dir.enabled = True
        for r in (self.risk, getattr(self, "arb_risk", None)):
            if r:
                r.resume()

    async def _loop(self) -> None:
        last_check = 0.0
        while not self.stop.is_set():
            await asyncio.sleep(0.1)
            if time.time() - last_check > 1:
                last_check = time.time()
                if self.start_equity is None:
                    self.start_equity = await self.total_equity()
                await self._check_targets()
            if not self.cfg.arbitrage:
                continue
            opps = scan(self.triangles, self.book, self.cfg.taker_fee, self.cfg.slippage_bps, self.cfg.stale_ms)
            self.scans += 1
            self.top = opps[:20]
            self.hist = _histogram(opps)
            if not opps:
                continue
            best = opps[0]
            if best.net_bps > self.best_seen_bps:
                self.best_seen_bps, self.best_seen_route = best.net_bps, best.triangle.name
            if best.net_bps < self.cfg.min_profit_bps or self.paused or self.halted:
                continue
            if time.time() - self.cooldown.get(best.triangle.name, 0) < 2:
                continue
            self.signals += 1
            await self._try_trade(best)

    async def _try_trade(self, opp: Opportunity) -> None:
        equity = await self.executor.equity()
        ok, why = self.arb_risk.allow(equity)
        if not ok:
            self.status = f"arbitrage paused: {why}"
            return
        self.status = "running"
        size = self.arb_risk.trade_size(self.cfg.trade_size, await self.executor.available(), opp.max_size)
        if size < 10:
            return
        self.cooldown[opp.triangle.name] = time.time()
        result = await self.executor.execute(opp.triangle, size, opp.net_bps)
        self.arb_risk.record(result.pnl)
        self.trades.appendleft(result)
        with TRADE_LOG.open("a") as f:
            f.write(json.dumps(result.to_dict()) + "\n")
        log.info("%s %s size=%.2f expected=%.1fbps realized=%.1fbps pnl=%.4f %s", result.mode, result.route,
                 size, result.expected_bps, result.realized_bps, result.pnl, result.note)

    async def state(self) -> dict:
        trades = list(self.trades)
        done = [t for t in trades if t.ok]
        equity = await self.total_equity() if self.executor else 0.0
        now = time.time()
        fresh = sum(1 for q in self.book.quotes.values() if now - q.ts < self.cfg.stale_ms / 1000)
        return {
            "mode": self.mode,
            "status": ("stopped: " + self.halted) if self.halted else "paused by you" if self.paused else self.status,
            "halted": self.halted,
            "cash": await self.executor.equity() if self.executor else 0.0,
            "start_equity": self.start_equity,
            "targets": {"profit_target_pct": self.cfg.profit_target_pct, "max_total_loss_pct": self.cfg.max_total_loss_pct,
                        "stop_loss_pct": self.cfg.stop_loss_pct, "take_profit_pct": self.cfg.take_profit_pct},
            "engines": {"arbitrage": self.cfg.arbitrage, "directional": self.cfg.directional, "news": self.news.enabled},
            "directional": self.dir.state() if self.dir else None,
            "news": self.news.state(),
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
            "total_pnl": equity - self.initial_equity if self.initial_equity else 0.0,
            "arb_pnl": sum(t.pnl for t in trades),
            "avg_expected_bps": sum(t.expected_bps for t in done) / len(done) if done else 0,
            "avg_realized_bps": sum(t.realized_bps for t in done) / len(done) if done else 0,
            "best_seen_bps": self.best_seen_bps if self.best_seen_bps > float("-inf") else None,
            "best_seen_route": self.best_seen_route,
            "risk": self.risk.state() if self.risk else {},
            "arb_risk": self.arb_risk.state() if getattr(self, "arb_risk", None) else {},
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
