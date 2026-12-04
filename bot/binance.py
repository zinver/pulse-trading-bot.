"""Binance spot: public market data (no key needed) + signed orders for live mode."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from urllib.parse import urlencode

import aiohttp

from .market import OrderBookCache, SymbolInfo

log = logging.getLogger("binance")

REST_MAIN = "https://api.binance.com"
REST_TEST = "https://testnet.binance.vision"
WS_MAIN = "wss://stream.binance.com:9443/stream?streams="
WS_TEST = "wss://stream.testnet.binance.vision/stream?streams="
STREAMS_PER_SOCKET = 100


class BinanceClient:
    def __init__(self, session: aiohttp.ClientSession, api_key: str = "", api_secret: str = "",
                 testnet: bool = False) -> None:
        self.session = session
        self.api_key = api_key
        self.api_secret = api_secret.encode()
        self.rest = REST_TEST if testnet else REST_MAIN
        self.ws = WS_TEST if testnet else WS_MAIN

    # ---------- public data ----------
    async def _get(self, path: str, params: dict | None = None):
        async with self.session.get(self.rest + path, params=params, timeout=aiohttp.ClientTimeout(total=20)) as r:
            r.raise_for_status()
            return await r.json()

    async def load_symbols(self, home_asset: str, max_symbols: int, min_quote_volume: float) -> list[SymbolInfo]:
        """Pick the most liquid spot pairs that can form triangles."""
        info = await self._get("/api/v3/exchangeInfo", {"permissions": "SPOT"})
        tickers = await self._get("/api/v3/ticker/24hr")
        last_price = {t["symbol"]: float(t["lastPrice"]) for t in tickers}
        quote_vol = {t["symbol"]: float(t["quoteVolume"]) for t in tickers}

        # approximate USD value of each asset, to rank volume across different quote assets
        usd = {home_asset: 1.0, "USDT": 1.0, "USDC": 1.0, "FDUSD": 1.0}
        for s in info["symbols"]:
            if s["quoteAsset"] in usd and s["baseAsset"] not in usd and last_price.get(s["symbol"]):
                usd[s["baseAsset"]] = last_price[s["symbol"]] * usd[s["quoteAsset"]]

        out: list[tuple[float, SymbolInfo]] = []
        for s in info["symbols"]:
            if s["status"] != "TRADING" or not s.get("isSpotTradingAllowed", True):
                continue
            if "MARKET" not in s.get("orderTypes", []):
                continue
            filt = {f["filterType"]: f for f in s["filters"]}
            lot = filt.get("LOT_SIZE", {})
            notional = filt.get("NOTIONAL") or filt.get("MIN_NOTIONAL") or {}
            vol_usd = quote_vol.get(s["symbol"], 0.0) * usd.get(s["quoteAsset"], 0.0)
            if vol_usd < min_quote_volume:
                continue
            out.append((vol_usd, SymbolInfo(
                symbol=s["symbol"], base=s["baseAsset"], quote=s["quoteAsset"],
                step_size=float(lot.get("stepSize", 0) or 0),
                min_qty=float(lot.get("minQty", 0) or 0),
                min_notional=float(notional.get("minNotional", 0) or 0),
            )))
        out.sort(key=lambda x: -x[0])
        return [s for _, s in out[:max_symbols]]

    async def stream_book_tickers(self, symbols: list[str], book: OrderBookCache, stop: asyncio.Event) -> None:
        chunks = [symbols[i:i + STREAMS_PER_SOCKET] for i in range(0, len(symbols), STREAMS_PER_SOCKET)]
        await asyncio.gather(*(self._ws_loop(c, book, stop) for c in chunks))

    async def _ws_loop(self, symbols: list[str], book: OrderBookCache, stop: asyncio.Event) -> None:
        url = self.ws + "/".join(f"{s.lower()}@bookTicker" for s in symbols)
        backoff = 1
        while not stop.is_set():
            try:
                async with self.session.ws_connect(url, heartbeat=20) as ws:
                    log.info("websocket connected (%d pairs)", len(symbols))
                    backoff = 1
                    async for msg in ws:
                        if stop.is_set():
                            break
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        d = json.loads(msg.data).get("data", {})
                        if "s" in d:
                            book.update(d["s"], float(d["b"]), float(d["B"]), float(d["a"]), float(d["A"]))
            except Exception as e:  # network drops happen; reconnect
                log.warning("websocket error: %s; reconnecting in %ss", e, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)

    # ---------- signed (live trading only) ----------
    async def _signed(self, method: str, path: str, params: dict):
        params = {**params, "timestamp": int(time.time() * 1000), "recvWindow": 5000}
        query = urlencode(params)
        sig = hmac.new(self.api_secret, query.encode(), hashlib.sha256).hexdigest()
        url = f"{self.rest}{path}?{query}&signature={sig}"
        async with self.session.request(method, url, headers={"X-MBX-APIKEY": self.api_key},
                                        timeout=aiohttp.ClientTimeout(total=10)) as r:
            data = await r.json()
            if r.status != 200:
                raise RuntimeError(f"Binance error {r.status}: {data}")
            return data

    async def account_balances(self) -> dict[str, float]:
        data = await self._signed("GET", "/api/v3/account", {"omitZeroBalances": "true"})
        return {b["asset"]: float(b["free"]) for b in data["balances"]}

    async def market_order(self, symbol: str, side: str, quantity: float | None = None,
                           quote_qty: float | None = None) -> dict:
        p = {"symbol": symbol, "side": side, "type": "MARKET", "newOrderRespType": "FULL"}
        if quote_qty is not None:
            p["quoteOrderQty"] = f"{quote_qty:.8f}".rstrip("0").rstrip(".")
        else:
            p["quantity"] = f"{quantity:.8f}".rstrip("0").rstrip(".")
        return await self._signed("POST", "/api/v3/order", p)
