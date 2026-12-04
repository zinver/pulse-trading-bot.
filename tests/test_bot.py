import asyncio

from bot.config import Config
from bot.executor import PaperExecutor
from bot.market import OrderBookCache, SymbolInfo
from bot.risk import RiskManager
from bot.triangular import build_triangles, evaluate

SYMS = [
    SymbolInfo("BTCUSDT", "BTC", "USDT", 0.00001, 0.00001, 5),
    SymbolInfo("ETHUSDT", "ETH", "USDT", 0.0001, 0.0001, 5),
    SymbolInfo("ETHBTC", "ETH", "BTC", 0.0001, 0.0001, 0.0001),
]


def book(ethbtc_ask: float) -> OrderBookCache:
    b = OrderBookCache()
    b.update("BTCUSDT", 99_999, 5, 100_000, 5)
    b.update("ETHUSDT", 4_000, 50, 4_001, 50)
    b.update("ETHBTC", ethbtc_ask - 0.00001, 50, ethbtc_ask, 50)
    return b


def test_builds_both_directions():
    tris = build_triangles(SYMS, "USDT")
    names = {t.name for t in tris}
    assert names == {"USDT → BTC → ETH → USDT", "USDT → ETH → BTC → USDT"}


def test_fair_prices_lose_money_after_fees():
    tri = next(t for t in build_triangles(SYMS, "USDT") if t.legs[0].symbol == "BTCUSDT")
    o = evaluate(tri, book(0.04), fee=0.001, slippage_bps=0, stale_ms=None)
    # 3 legs x 0.1% fee ~= -30 bps, plus the spread
    assert -32 < o.net_bps < -29
    assert abs(o.gross_bps) < 1


def test_mispricing_detected_and_fee_math():
    tri = next(t for t in build_triangles(SYMS, "USDT") if t.legs[0].symbol == "BTCUSDT")
    o = evaluate(tri, book(0.0396), fee=0.001, slippage_bps=0, stale_ms=None)  # ETH 1% cheap in BTC
    expected_gross = (1 / 100_000) / 0.0396 * 4_000 - 1
    assert abs(o.gross_bps - expected_gross * 10_000) < 1e-6
    assert abs(o.net_bps - ((1 + expected_gross) * 0.999 ** 3 - 1) * 10_000) < 1e-6
    assert o.net_bps > 60


def test_paper_fill_matches_expectation():
    cfg = Config(latency_ms=0, slippage_bps=0, taker_fee=0.001, starting_balance=1000)
    b = book(0.0396)
    ex = PaperExecutor(cfg, b, {s.symbol: s for s in SYMS})
    tri = next(t for t in build_triangles(SYMS, "USDT") if t.legs[0].symbol == "BTCUSDT")
    o = evaluate(tri, b, cfg.taker_fee, 0, None)
    r = asyncio.run(ex.execute(tri, 100, o.net_bps))
    assert r.ok
    # lot-size rounding makes the real result a bit worse than the ideal estimate, never better
    assert r.realized_bps <= o.net_bps + 1e-6
    assert r.realized_bps > o.net_bps - 15
    assert abs(ex.balance - (1000 + r.pnl)) < 1e-9


def test_daily_loss_stop():
    cfg = Config(daily_loss_limit_pct=3, max_consecutive_losses=100)
    rm = RiskManager(cfg, 1000)
    assert rm.allow(1000)[0]
    rm.record(-31)
    ok, why = rm.allow(969)
    assert not ok and "daily loss" in why


def test_consecutive_losses_stop():
    cfg = Config(max_consecutive_losses=3, max_trades_per_min=100)
    rm = RiskManager(cfg, 1000)
    for _ in range(3):
        rm.record(-0.01)
    assert not rm.allow(1000)[0]
    rm.resume()
    assert rm.allow(1000)[0]


def test_trade_size_caps():
    cfg = Config(max_trade_size=100)
    rm = RiskManager(cfg, 1000)
    assert rm.trade_size(500, 1000, 10_000) == 100
    assert rm.trade_size(50, 30, 10_000) == 30
    assert rm.trade_size(50, 1000, 20) == 16


def test_env_inline_comments(tmp_path, monkeypatch):
    import os
    from bot.config import Config
    for k in ("MAX_SYMBOLS", "BINANCE_TESTNET", "TAKER_FEE", "BINANCE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    f = tmp_path / ".env"
    f.write_text("MAX_SYMBOLS=300   # most liquid pairs\nBINANCE_TESTNET=true  # fake money\n"
                 "TAKER_FEE=0.001\nBINANCE_API_KEY='ab#cd'\n# full comment\n")
    c = Config.from_env(f)
    assert c.max_symbols == 300 and c.testnet is True and c.taker_fee == 0.001
    assert os.environ["BINANCE_API_KEY"] == "ab#cd"
