# Pulse

Pulse is a Binance triangular-arbitrage bot. It watches hundreds of Binance spot pairs live, looks for three-way price gaps
(for example USDT → BTC → ETH → USDT), counts fees and slippage, and trades only when the
gap is still positive after costs. It runs 24/7 with a web dashboard.

**It starts in paper mode (fake money).** Real trading needs two settings turned on on purpose.

## Read this first (honest part)

- The viral "$68 → $750k" story has no proof. Treat it as marketing.
- Binance charges 0.1% per trade. A triangle is 3 trades, so a gap must beat about **0.3%**
  just to break even. On liquid pairs such gaps are rare and last milliseconds, and
  professional firms with servers next to the exchange take them first.
- The paper mode fills your order 150 ms *after* the bot sees the gap, on purpose. In testing,
  most trades that looked profitable when spotted were losers by the time they filled.
  That is the real problem with this strategy, and the bot shows it to you instead of hiding it.
- Expect paper results near zero or slightly negative. If a strategy can't make money on paper
  for weeks, it will not make money live. **No profit is guaranteed. Only risk money you can lose.**

## Run it

You need Python 3.10+.

```bash
cd pulse
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # Windows: copy .env.example .env

python main.py                   # real Binance prices, fake money
```

Open **http://127.0.0.1:8080** in your browser.

No internet access to Binance (or Binance blocked in your country)? Try the offline demo:

```bash
SIMULATE=true python main.py     # Windows PowerShell: $env:SIMULATE="true"; python main.py
```

## Strategies, backtesting and news

Besides arbitrage, Pulse runs six directional strategies on spot (buy low, sell higher, no leverage):

| Strategy | Idea |
|---|---|
| trend | Fast average crosses above slow average in an uptrend; trailing stop |
| dip | Sharp dip (RSI low, under Bollinger band) inside an uptrend; sell on the bounce |
| breakout | Price breaks the highest high of the last 20 or 55 candles |
| macd | MACD momentum cross above zero |
| supertrend | ATR band flips to uptrend; the band is the stop |
| rsi-trend | Pullback and recovery while the 50 average is above the 200 |

**How a strategy gets chosen:** for each of the 15 most traded coins, Pulse downloads ~60 days of
15-minute candles, tunes all 20 strategy variants on the first 70%, and checks the winner on the
last 30%, which it never saw. Only coins where the winner *also* made money on that unseen part
are traded. This repeats every 24 hours. Passing the test does not guarantee future profit; it
only filters out strategies that clearly don't work.

**Every trade** has a stop-loss (`STOP_LOSS_PCT`, default 3%, or tighter if the strategy says so)
and either a strategy exit, a trailing stop, or a take-profit.

**Whole account:** set `PROFIT_TARGET_PCT` (e.g. 5) and Pulse sells everything and stops once
it's up that much. `MAX_TOTAL_LOSS_PCT` (default 10) does the same on the way down.

**News:** every 5 minutes Pulse reads CoinDesk, Cointelegraph, Decrypt and Bitcoin Magazine.
Serious bad news (hacks, bans, crashes, delistings) blocks new buys for 2 hours market-wide or
12 hours for the coin named. Good news never triggers a buy on its own.

You can run a backtest report without trading: `python backtest_report.py`.

## Stop it

- Click **Pause** on the dashboard, or
- create an empty file named `STOP` in the folder (the bot stops trading at once), or
- press Ctrl+C.

## Risk limits (in `.env`)

| Setting | Default | What it does |
|---|---|---|
| `MAX_TRADE_SIZE` | 100 | Never trade more than this per route |
| `DAILY_LOSS_LIMIT_PCT` | 3 | Stops for the rest of the day (UTC) after losing 3% |
| `MAX_CONSECUTIVE_LOSSES` | 5 | Stops after 5 losses in a row; press Resume to restart |
| `MAX_TRADES_PER_MIN` | 10 | Rate limit |
| `MIN_PROFIT_BPS` | 5 | Trade only if expected net profit ≥ 0.05% after fees |

## Going live (only after weeks of paper trading)

1. Try **Binance Spot Testnet** first: get testnet keys at https://testnet.binance.vision,
   keep `BINANCE_TESTNET=true`.
2. For real money: create an API key on Binance with **Spot trading ON, Withdrawals OFF**,
   restricted to your IP address.
3. Put the keys **only in your own `.env` file**. Never paste them in chat, email or code.
4. Set `LIVE_TRADING=true`, `I_UNDERSTAND_THE_RISK=yes`, and `BINANCE_TESTNET=false`.
5. Keep `MAX_TRADE_SIZE` small. Live trades go leg by leg; if one leg fails the bot
   sells back to USDT, which can lose money.

## How it works

| File | Job |
|---|---|
| `bot/binance.py` | Picks the most liquid pairs, streams best bid/ask over websockets, sends signed orders |
| `bot/triangular.py` | Builds every USDT → A → B → USDT route and computes profit after fees and slippage |
| `bot/executor.py` | Paper fills (with delay, lot-size rounding, minimums) and live market orders |
| `bot/risk.py` | Trade size caps, daily loss stop, losing streak stop, STOP file |
| `bot/engine.py` | Main loop: scan 10× a second, trade the best route if risk allows |
| `bot/simfeed.py` | Fake market for offline testing |
| `web/index.html` | Dashboard |

Every trade is also saved to `trades.jsonl`. Run the tests with `pytest`.
