"""Crypto news filter.

Reads public RSS feeds every few minutes and scores each headline with a simple keyword
model. It is used as a brake, not an accelerator: serious bad news (hacks, bans, crashes,
delistings) blocks new buys for a while, for one coin or the whole market. Good news never
forces a buy, because chasing headlines usually means buying after the move.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

import aiohttp

log = logging.getLogger("news")

FEEDS = [
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
    "https://bitcoinmagazine.com/.rss/full/",
]

SEVERE = ["hack", "hacked", "exploit", "exploited", "drained", "stolen", "rug pull", "rugpull", "insolvent",
          "bankrupt", "bankruptcy", "halts withdrawals", "suspends withdrawals", "frozen", "delist", "delisting",
          "ban ", "bans ", "banned", "crackdown", "sec sues", "lawsuit", "charged", "fraud", "ponzi", "depeg",
          "de-peg", "liquidation cascade", "crash", "crashes", "plunge", "plunges", "collapse", "collapses"]
NEGATIVE = ["falls", "drops", "slides", "sell-off", "selloff", "bearish", "outflows", "fear", "warning", "probe",
            "investigation", "fine", "fined", "dump", "decline", "slump", "tumbles", "losses", "risk-off"]
POSITIVE = ["surge", "surges", "rally", "rallies", "soars", "jumps", "record high", "all-time high", "ath",
            "approval", "approved", "etf inflows", "inflows", "bullish", "adoption", "partnership", "upgrade",
            "launches", "gains", "climbs", "rebound"]

NAMES = {"BTC": ["bitcoin", "btc"], "ETH": ["ethereum", "ether", "eth"], "BNB": ["bnb", "binance coin"],
         "SOL": ["solana", "sol"], "XRP": ["xrp", "ripple"], "ADA": ["cardano", "ada"], "DOGE": ["dogecoin", "doge"],
         "TRX": ["tron", "trx"], "LINK": ["chainlink", "link"], "AVAX": ["avalanche", "avax"], "DOT": ["polkadot", "dot"],
         "LTC": ["litecoin", "ltc"], "BCH": ["bitcoin cash", "bch"], "UNI": ["uniswap", "uni"], "ATOM": ["cosmos", "atom"],
         "NEAR": ["near protocol", "near"], "APT": ["aptos", "apt"], "ARB": ["arbitrum", "arb"], "OP": ["optimism"],
         "FIL": ["filecoin", "fil"], "INJ": ["injective", "inj"], "SUI": ["sui"], "PEPE": ["pepe"], "SHIB": ["shiba", "shib"],
         "XLM": ["stellar", "xlm"], "ETC": ["ethereum classic", "etc"], "AAVE": ["aave"], "TON": ["toncoin", "ton"],
         "USDT": ["tether", "usdt"], "USDC": ["usdc", "circle"]}
MARKET_WIDE = ["crypto market", "cryptocurrency market", "crypto markets", "stablecoin", "binance", "sec ", "fed ",
               "federal reserve", "interest rate", "regulation", "all crypto", "crypto exchange"]


@dataclass
class Headline:
    title: str
    link: str
    source: str
    ts: float
    score: int           # negative = bad news
    severe: bool
    coins: list[str]
    market_wide: bool

    def to_dict(self) -> dict:
        return {"title": self.title, "link": self.link, "source": self.source, "ts": self.ts,
                "score": self.score, "severe": self.severe, "coins": self.coins, "market_wide": self.market_wide}


def score_headline(title: str) -> tuple[int, bool, list[str], bool]:
    t = " " + title.lower() + " "
    severe = any(k in t for k in SEVERE)
    score = -3 * sum(k in t for k in SEVERE) - sum(k in t for k in NEGATIVE) + sum(k in t for k in POSITIVE)
    coins = []
    for sym, names in NAMES.items():
        if any(re.search(rf"(?<![a-z]){re.escape(n)}(?![a-z])", t) for n in names):
            coins.append(sym)
    market = any(k in t for k in MARKET_WIDE) or "BTC" in coins
    return score, severe, coins, market


def parse_feed(xml_text: str, source: str) -> list[Headline]:
    out = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return out
    for item in root.iter():
        if not item.tag.endswith("item") and not item.tag.endswith("entry"):
            continue
        title = link = date = ""
        for ch in item:
            tag = ch.tag.split("}")[-1]
            if tag == "title":
                title = html.unescape((ch.text or "").strip())
            elif tag == "link":
                link = (ch.text or ch.get("href") or "").strip()
            elif tag in ("pubDate", "published", "updated"):
                date = (ch.text or "").strip()
        if not title:
            continue
        try:
            ts = parsedate_to_datetime(date).timestamp()
        except Exception:
            try:
                from datetime import datetime
                ts = datetime.fromisoformat(date.replace("Z", "+00:00")).timestamp()
            except Exception:
                ts = time.time()
        sc, sev, coins, mkt = score_headline(title)
        out.append(Headline(title, link, source, ts, sc, sev, coins, mkt))
    return out


class NewsFilter:
    def __init__(self, enabled: bool = True, market_block_h: float = 2, coin_block_h: float = 12,
                 max_age_h: float = 24) -> None:
        self.enabled = enabled
        self.market_block_h, self.coin_block_h, self.max_age_h = market_block_h, coin_block_h, max_age_h
        self.headlines: dict[str, Headline] = {}
        self.last_ok: float | None = None
        self.error: str | None = None

    def add(self, items: list[Headline]) -> None:
        for h in items:
            self.headlines.setdefault(h.link or h.title, h)
        cutoff = time.time() - self.max_age_h * 3600
        self.headlines = {k: h for k, h in self.headlines.items() if h.ts >= cutoff}

    def market_block(self, now: float | None = None) -> Headline | None:
        """Serious market-wide bad news in the last few hours blocks all new buys."""
        now = now or time.time()
        for h in sorted(self.headlines.values(), key=lambda h: -h.ts):
            if h.severe and h.market_wide and now - h.ts < self.market_block_h * 3600:
                return h
        return None

    def coin_block(self, coin: str, now: float | None = None) -> Headline | None:
        now = now or time.time()
        for h in sorted(self.headlines.values(), key=lambda h: -h.ts):
            if coin in h.coins and h.score <= -3 and now - h.ts < self.coin_block_h * 3600:
                return h
        return None

    def mood(self, hours: float = 6) -> float:
        """Average headline score over recent hours. Below zero = more bad news than good."""
        now = time.time()
        recent = [h.score for h in self.headlines.values() if now - h.ts < hours * 3600]
        return sum(recent) / len(recent) if recent else 0.0

    async def run(self, session: aiohttp.ClientSession, stop: asyncio.Event, every_s: int = 300) -> None:
        if not self.enabled:
            return
        while not stop.is_set():
            got, errors = 0, []
            for url in FEEDS:
                try:
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=15),
                                           headers={"User-Agent": "Mozilla/5.0 (Pulse news reader)"}) as r:
                        r.raise_for_status()
                        items = parse_feed(await r.text(), url.split("/")[2].replace("www.", ""))
                        self.add(items)
                        got += len(items)
                except Exception as e:
                    errors.append(f"{url.split('/')[2]}: {e.__class__.__name__}")
            if got:
                self.last_ok, self.error = time.time(), None
                log.info("news: %d headlines, mood %.2f", len(self.headlines), self.mood())
            else:
                self.error = "could not load any news feed (" + "; ".join(errors) + ")"
                log.warning(self.error)
            try:
                await asyncio.wait_for(stop.wait(), every_s)
            except asyncio.TimeoutError:
                pass

    def state(self) -> dict:
        mb = self.market_block()
        items = sorted(self.headlines.values(), key=lambda h: -h.ts)[:25]
        return {"enabled": self.enabled, "count": len(self.headlines), "mood": self.mood(), "error": self.error,
                "last_ok": self.last_ok, "market_block": mb.title if mb else None,
                "items": [h.to_dict() for h in items]}
