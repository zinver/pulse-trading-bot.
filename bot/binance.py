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
# Backups for market data only, used when an internet provider blocks the main hosts
REST_DATA_HOSTS = [REST_MAIN, "https://data-api.binance.vision", "https://api1.binance.com",
                   "https://api2.binance.com", "https://api3.binance.com"]
WS_DATA_HOSTS = [WS_MAIN, "wss://stream.binance.com:443/stream?streams=",
                 "wss://data-stream.binance.vision/stream?streams="]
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
        self.ws_hosts = [self.ws] if testnet else list(WS_DATA_HOSTS)

    # ---------- public data ----------
    async def _get(self, path: str, params: dict | None = None):
        hosts = [self.rest] + [h for h in REST_DATA_HOSTS if h != self.rest and self.rest == REST_MAIN]
        errors = []
        for host in hosts:
            try:
                async with self.session.get(host + path, params=params,
                                            timeout=aiohttp.ClientTimeout(total=15)) as r:
                    r.raise_for_status()
                    data = await r.json()
                if host != self.rest:
                    log.warning("%s is unreachable from your network, using %s instead", self.rest, host)
                    self.rest = host
                return data
            except Exception as e:
                errors.append(f"{host}: {e.__class__.__name__} {e}")
        raise ConnectionError("Could not reach Binance on any address:\n  " + "\n  ".join(errors))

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

    async def klines(self, symbol: str, interval: str = "15m", limit: int = 1000,
                     end_time: int | None = None) -> list[list]:
        p = {"symbol": symbol, "interval": interval, "limit": limit}
        if end_time:
            p["endTime"] = end_time
        return await self._get("/api/v3/klines", p)

    async def stream_book_tickers(self, symbols: list[str], book: OrderBookCache, stop: asyncio.Event) -> None:
        chunks = [symbols[i:i + STREAMS_PER_SOCKET] for i in range(0, len(symbols), STREAMS_PER_SOCKET)]
        await asyncio.gather(*(self._ws_loop(c, book, stop) for c in chunks))

    async def _ws_loop(self, symbols: list[str], book: OrderBookCache, stop: asyncio.Event) -> None:
        path = "/".join(f"{s.lower()}@bookTicker" for s in symbols)
        backoff, attempt = 1, 0
        while not stop.is_set():
            base = self.ws_hosts[attempt % len(self.ws_hosts)]
            attempt += 1
            try:
                async with self.session.ws_connect(base + path, heartbeat=20,
                                                   timeout=aiohttp.ClientWSTimeout(ws_close=10)) as ws:
                    log.info("websocket connected to %s (%d pairs)", base.split("/stream")[0], len(symbols))
                    attempt -= 1  # stay on the host that works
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
                log.warning("websocket %s failed: %s %s; trying next address in %ss",
                            base.split("/stream")[0], e.__class__.__name__, e, backoff)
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
