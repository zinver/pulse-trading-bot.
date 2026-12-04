import asyncio

from bot.backtest import run, select
from bot.candles import synthetic
from bot.config import Config
from bot.news import NewsFilter, parse_feed, score_headline
from bot.strategies import Candle, Strategy, candidates


def test_every_strategy_runs_without_errors():
    cs = synthetic(3000, seed=1)
    for s in candidates():
        r = run(s, cs)
        assert r.trades >= 0 and r.max_drawdown_pct >= 0


def test_no_peeking_at_the_future():
    """Changing candles after bar k must not change any decision made before bar k."""
    cs = synthetic(2500, seed=7)
    k = 1800
    altered = cs[:k] + [Candle(c.t, c.o * 3, c.h * 3, c.l * 3, c.c * 3, c.v) for c in cs[k:]]
    for s in candidates():
        a, b = s.indicators(cs), s.indicators(altered)
        for i in range(s.warmup, k - 1):
            assert s.entry(a, i) == s.entry(b, i), s.label()


class AlwaysIn(Strategy):
    name = "always"

    def indicators(self, cs):
        return {"c": [c.c for c in cs], "atr": [0.0] * len(cs)}

    def entry(self, d, i):
        return True

    def exit(self, d, i, entry_i):
        return i - entry_i >= 1

    def stop(self, d, i, entry_price, peak):
        return 0.0

    @property
    def warmup(self):
        return 1


def test_fees_make_flat_prices_lose():
    cs = [Candle(i, 100, 100, 100, 100, 1) for i in range(200)]
    r = run(AlwaysIn(), cs, fee=0.001, slippage_bps=0)
    assert r.trades > 10
    assert all(abs(x - (0.999 ** 2 - 1)) < 1e-12 for x in r.trade_returns)
    assert r.return_pct < 0


def test_stop_loss_triggers():
    cs = [Candle(i, 100, 100, 100, 100, 1) for i in range(5)]
    cs += [Candle(5, 100, 100, 80, 85, 1)] + [Candle(i, 85, 85, 85, 85, 1) for i in range(6, 10)]

    class StopAt95(AlwaysIn):
        def exit(self, d, i, entry_i):
            return False

        def stop(self, d, i, entry_price, peak):
            return 95.0

    r = run(StopAt95(), cs, fee=0, slippage_bps=0)
    assert abs(r.trade_returns[0] - (-0.05)) < 1e-9


def test_selection_rejects_random_noise_more_often_than_not():
    rejected = sum(select("X", synthetic(4000, seed=s)).chosen is None for s in range(100, 106))
    assert rejected >= 1


def test_news_scoring_and_blocks():
    s, severe, coins, market = score_headline("Major exchange hacked, $200M in Ethereum stolen")
    assert severe and s <= -3 and "ETH" in coins
    s2, severe2, coins2, _ = score_headline("Bitcoin rallies to record high as ETF inflows surge")
    assert s2 > 0 and not severe2 and "BTC" in coins2
    xml = """<rss><channel>
      <item><title>Solana network exploit drains $40M</title><link>https://x/1</link>
            <pubDate>Fri, 04 Dec 2026 15:00:00 GMT</pubDate></item>
      <item><title>Crypto market crash wipes out $100B</title><link>https://x/2</link>
            <pubDate>Fri, 04 Dec 2026 15:10:00 GMT</pubDate></item></channel></rss>"""
    items = parse_feed(xml, "test")
    assert len(items) == 2
    nf = NewsFilter(max_age_h=1e9)
    nf.add(items)
    now = items[1].ts + 600
    assert nf.coin_block("SOL", now) is not None
    assert nf.coin_block("ADA", now) is None
    assert nf.market_block(now) is not None
    assert nf.market_block(now + 3 * 3600) is None


def test_profit_target_sells_everything_and_stops():
    from bot.engine import Engine

    class FakeDir:
        def __init__(self):
            self.enabled, self.sold = True, None

        def positions_value(self):
            return 0.0

        async def sell_all(self, reason):
            self.sold = reason

    class FakeEx:
        balance = 1100.0

        async def equity(self):
            return self.balance

    e = Engine(Config(profit_target_pct=10, max_total_loss_pct=10))
    e.executor, e.dir, e.start_equity = FakeEx(), FakeDir(), 1000.0
    asyncio.run(e._check_targets())
    assert e.halted and "profit target" in e.halted and e.dir.sold == "profit target" and not e.dir.enabled

    e2 = Engine(Config(profit_target_pct=0, max_total_loss_pct=10))
    ex2 = FakeEx(); ex2.balance = 899.0
    e2.executor, e2.dir, e2.start_equity = ex2, FakeDir(), 1000.0
    asyncio.run(e2._check_targets())
    assert e2.halted and "loss" in e2.halted
