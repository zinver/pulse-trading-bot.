"""Directional trading: pick the strategy that worked for each coin, then trade it.

Flow:
  1. Every RESELECT_HOURS, download ~60 days of candles for the most traded USDT coins and
     run walk-forward selection (bot/backtest.py). Coins with no strategy that passed on
     unseen data are not traded at all.
  2. After each candle closes, check the chosen strategy for each coin:
     buy signals open a position (if risk, news and limits allow); sell signals close it.
  3. Every few seconds, check live prices against each position's stop-loss and take-profit.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import asdict, dataclass

from .backtest import Selection, select
from .candles import INTERVAL_MS, history
from .config import Config
from .market import OrderBookCache, SymbolInfo
from .news import NewsFilter
from .risk import RiskManager
from .strategies import Candle, Strategy, by_label

log = logging.getLogger("strategy")
STABLES = {"USDT", "USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "EUR", "AEUR", "USDE", "XUSD", "USD1"}


@dataclass
class Position:
    symbol: str
    coin: str
    strategy: str
    qty: float
    entry_price: float
    cost: float             # home asset spent, fees included
    stop: float
    target: float | None
    peak: float
    opened: float
    entry_bar: int          # open time of the candle when we entered


@dataclass
class ClosedTrade:
    symbol: str
    strategy: str
    entry_price: float
    exit_price: float
    cost: float
    proceeds: float
    opened: float
    closed: float
    reason: str

    @property
    def pnl(self) -> float:
        return self.proceeds - self.cost

    def to_dict(self) -> dict:
        d = asdict(self)
        d["pnl"] = self.pnl
        d["pnl_pct"] = self.pnl / self.cost * 100 if self.cost else 0
        return d


class Directional:
    def __init__(self, cfg: Config, data_client, book: OrderBookCache, symbols: dict[str, SymbolInfo],
                 executor, risk: RiskManager, news: NewsFilter, live_client=None, interval_ms: int | None = None) -> None:
        self.cfg = cfg
        self.data = data_client
        self.book = book
        self.symbols = symbols
        self.ex = executor
        self.risk = risk
        self.news = news
        self.live = live_client if cfg.is_live else None
        self.interval = cfg.interval
        self.interval_ms = interval_ms or INTERVAL_MS[cfg.interval]
        self.selections: dict[str, Selection] = {}
        self.positions: dict[str, Position] = {}
        self.closed: deque[ClosedTrade] = deque(maxlen=200)
        self.last_bar: dict[str, int] = {}
        self.last_select = 0.0
        self.status = "waiting"
        self.blocked: dict[str, str] = {}   # symbol -> why it skipped its last buy signal
        self.enabled = True                 # turned off by the profit target / total stop

    # ---------- prices ----------
    def bid(self, sym: str, fallback: float) -> float:
        q = self.book.get(sym, 10_000)
        return q.bid if q else fallback

    def ask(self, sym: str, fallback: float) -> float:
        q = self.book.get(sym, 10_000)
        return q.ask if q else fallback

    def positions_value(self) -> float:
        return sum(p.qty * self.bid(p.symbol, p.entry_price) for p in self.positions.values())

    # ---------- selection ----------
    def universe(self) -> list[str]:
        home = self.cfg.home_asset
        out = [s.symbol for s in self.symbols.values() if s.quote == home and s.base not in STABLES]
        return out[: self.cfg.select_coins]   # symbols are already sorted by volume

    async def reselect(self) -> None:
        self.status = "backtesting strategies on past prices"
        bars = int(self.cfg.history_days * 86_400_000 / self.interval_ms)
        new: dict[str, Selection] = {}
        for sym in self.universe():
            try:
                cs = await history(self.data, sym, self.interval, bars)
                sel = await asyncio.to_thread(select, sym, cs, self.cfg.taker_fee, self.cfg.slippage_bps)
            except Exception as e:
                log.warning("selection for %s failed: %s", sym, e)
                continue
            new[sym] = sel
            log.info("%-10s %-40s %s%s", sym, sel.chosen or "-", sel.reason,
                     f" (unseen data: {sel.test.return_pct:+.1f}%, {sel.test.trades} trades)" if sel.test else "")
        self.selections = new
        self.last_select = time.time()
        n = sum(1 for s in new.values() if s.chosen)
        self.status = f"trading {n} coins" if n else "no strategy passed testing; not trading"

    # ---------- orders ----------
    async def _buy(self, sym: str, strat: Strategy, ind: dict, i: int, bar_t: int, last_close: float) -> None:
        equity = await self.equity()
        size = min(equity * self.cfg.position_pct / 100, self.cfg.max_position, await self.ex.available())
        info = self.symbols[sym]
        if size < max(10.0, info.min_notional * 1.1):
            self.blocked[sym] = "not enough free balance"
            return
        if self.live:
            r = await self.live.market_order(sym, "BUY", quote_qty=size)
            qty = float(r["executedQty"]) - sum(float(f["commission"]) for f in r.get("fills", [])
                                                 if f["commissionAsset"] == info.base)
            cost = float(r["cummulativeQuoteQty"])
            price = cost / float(r["executedQty"])
        else:
            price = self.ask(sym, last_close) * (1 + self.cfg.slippage_bps / 10_000)
            qty = info.round_qty(size / price)
            cost = qty * price
            qty *= 1 - self.cfg.taker_fee
            self.ex.balance -= cost
        atr_now = ind["atr"][i] or 0
        stop = strat.stop(ind, i, price, price)
        if self.cfg.stop_loss_pct > 0:
            stop = max(stop, price * (1 - self.cfg.stop_loss_pct / 100))
        target = strat.take_profit(ind, i, price)
        if self.cfg.take_profit_pct > 0:
            tp = price * (1 + self.cfg.take_profit_pct / 100)
            target = min(target, tp) if target else tp
        self.positions[sym] = Position(sym, info.base, strat.label(), qty, price, cost, stop, target, price,
                                       time.time(), bar_t)
        self.blocked.pop(sym, None)
        log.info("BUY  %s %.6f @ %.6g (%s) stop %.6g target %s, ATR %.4g", sym, qty, price, strat.label(), stop,
                 f"{target:.6g}" if target else "-", atr_now)

    async def _sell(self, sym: str, reason: str) -> None:
        p = self.positions.pop(sym)
        info = self.symbols[sym]
        if self.live:
            try:
                r = await self.live.market_order(sym, "SELL", quantity=info.round_qty(p.qty))
            except Exception:
                self.positions[sym] = p   # keep tracking it so we try again
                raise
            proceeds = float(r["cummulativeQuoteQty"]) - sum(float(f["commission"]) for f in r.get("fills", [])
                                                            if f["commissionAsset"] == self.cfg.home_asset)
            price = float(r["cummulativeQuoteQty"]) / float(r["executedQty"])
        else:
            price = self.bid(sym, p.entry_price) * (1 - self.cfg.slippage_bps / 10_000)
            proceeds = p.qty * price * (1 - self.cfg.taker_fee)
            self.ex.balance += proceeds
        t = ClosedTrade(sym, p.strategy, p.entry_price, price, p.cost, proceeds, p.opened, time.time(), reason)
        self.closed.appendleft(t)
        self.risk.record(t.pnl)
        log.info("SELL %s @ %.6g (%s) pnl %+.4f (%+.2f%%)", sym, price, reason, t.pnl, t.pnl / t.cost * 100)

    async def sell_all(self, reason: str) -> None:
        for sym in list(self.positions):
            try:
                await self._sell(sym, reason)
            except Exception as e:
                log.error("could not sell %s: %s", sym, e)

    async def equity(self) -> float:
        return await self.ex.equity() + self.positions_value()

    # ---------- main loop ----------
    async def check_stops(self) -> None:
        for sym, p in list(self.positions.items()):
            px = self.bid(sym, 0)
            if not px:
                continue
            if px <= p.stop:
                await self._sell(sym, "stop-loss")
            elif p.target and px >= p.target:
                await self._sell(sym, "take-profit")

    async def on_bar(self, paused: bool) -> None:
        watch = {s for s, sel in self.selections.items() if sel.chosen} | set(self.positions)
        for sym in watch:
            sel = self.selections.get(sym)
            label = self.positions[sym].strategy if sym in self.positions else sel.chosen
            strat = by_label(label)
            try:
                cs: list[Candle] = await history(self.data, sym, self.interval, 400)
            except Exception as e:
                log.warning("candles for %s failed: %s", sym, e)
                continue
            if len(cs) < strat.warmup + 2 or self.last_bar.get(sym) == cs[-1].t:
                continue
            self.last_bar[sym] = cs[-1].t
            ind = strat.indicators(cs)
            i = len(cs) - 1
            if sym in self.positions:
                p = self.positions[sym]
                p.peak = max(p.peak, cs[i].c)
                p.stop = max(p.stop, strat.stop(ind, i, p.entry_price, p.peak))
                entry_i = next((k for k in range(i, -1, -1) if cs[k].t <= p.entry_bar), 0)
                if strat.exit(ind, i, entry_i):
                    await self._sell(sym, "strategy exit")
                continue
            if paused or not self.enabled or not strat.entry(ind, i):
                continue
            why = None
            ok, risk_why = self.risk.allow(await self.equity())
            if not ok:
                why = f"risk: {risk_why}"
            elif len(self.positions) >= self.cfg.max_positions:
                why = f"already {len(self.positions)} positions open"
            elif (h := self.news.market_block()):
                why = f"bad market news: {h.title[:80]}"
            elif (h := self.news.coin_block(self.symbols[sym].base)):
                why = f"bad news for {self.symbols[sym].base}: {h.title[:80]}"
            if why:
                self.blocked[sym] = why
                log.info("skip BUY %s: %s", sym, why)
                continue
            await self._buy(sym, strat, ind, i, cs[i].t, cs[i].c)

    async def run(self, stop: asyncio.Event, paused) -> None:
        await self.reselect()
        next_bar = 0.0
        while not stop.is_set():
            try:
                await self.check_stops()
                now = time.time()
                if now - self.last_select > self.cfg.reselect_hours * 3600:
                    await self.reselect()
                if now >= next_bar:
                    await self.on_bar(paused())
                    # wake a few seconds after the next candle closes
                    step = self.interval_ms / 1000
                    next_bar = (now // step + 1) * step + min(5, step / 4)
            except Exception as e:
                log.error("strategy loop error: %s", e)
            await asyncio.sleep(min(5, self.interval_ms / 4000))

    def state(self) -> dict:
        sels = []
        for sym, s in self.selections.items():
            pos = self.positions.get(sym)
            sels.append({**s.to_dict(), "position": asdict(pos) if pos else None,
                         "price": self.bid(sym, 0) or None, "blocked": self.blocked.get(sym)})
        sels.sort(key=lambda x: (x["chosen"] is None, -(x["test"]["return_pct"] if x["test"] else -1e9)))
        return {"status": self.status, "enabled": self.enabled, "selections": sels,
                "positions": [{**asdict(p), "price": self.bid(p.symbol, p.entry_price),
                               "value": p.qty * self.bid(p.symbol, p.entry_price)} for p in self.positions.values()],
                "closed": [t.to_dict() for t in list(self.closed)[:50]],
                "positions_value": self.positions_value(),
                "last_select": self.last_select, "interval": self.interval}
