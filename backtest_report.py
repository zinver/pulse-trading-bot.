"""Print which strategy Pulse would pick for each coin, using real Binance history.

    python backtest_report.py            # 15 coins, 60 days of 15m candles
"""
import asyncio

import aiohttp

from bot.backtest import select
from bot.binance import BinanceClient
from bot.candles import INTERVAL_MS, history
from bot.config import Config
from bot.directional import STABLES


async def main() -> None:
    cfg = Config.from_env()
    async with aiohttp.ClientSession() as session:
        c = BinanceClient(session)
        syms = await c.load_symbols(cfg.home_asset, cfg.max_symbols, cfg.min_quote_volume)
        coins = [s.symbol for s in syms if s.quote == cfg.home_asset and s.base not in STABLES][: cfg.select_coins]
        bars = int(cfg.history_days * 86_400_000 / INTERVAL_MS[cfg.interval])
        print(f"{'coin':10} {'strategy':40} {'train':>8} {'unseen':>8} {'trades':>6} {'win%':>5} {'buy&hold':>9}  verdict")
        for sym in coins:
            cs = await history(c, sym, cfg.interval, bars)
            s = select(sym, cs, cfg.taker_fee, cfg.slippage_bps)
            tr, te = s.train, s.test
            print(f"{sym:10} {(s.chosen or (tr.strategy if tr else '-')):40} "
                  f"{(f'{tr.return_pct:+.1f}%' if tr else '-'):>8} {(f'{te.return_pct:+.1f}%' if te else '-'):>8} "
                  f"{(te.trades if te else 0):>6} {(f'{te.win_rate:.0f}' if te else '-'):>5} "
                  f"{(f'{te.buy_hold_pct:+.1f}%' if te else '-'):>9}  {s.reason}")


if __name__ == "__main__":
    asyncio.run(main())
