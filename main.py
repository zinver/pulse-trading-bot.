"""Pulse: start the bot and its dashboard.

    python main.py              # real Binance prices, paper trading (default)
    SIMULATE=true python main.py   # offline fake market, for a quick demo
"""
import asyncio
import logging

from aiohttp import web

from bot.config import Config
from bot.engine import Engine
from bot.server import make_app


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    cfg = Config.from_env()
    engine = Engine(cfg)
    runner = web.AppRunner(make_app(engine))
    await runner.setup()
    await web.TCPSite(runner, cfg.host, cfg.port).start()
    banner = "LIVE TRADING WITH REAL MONEY" + (" (TESTNET)" if cfg.testnet else "") if cfg.is_live else engine.mode.upper()
    print(f"\n  PULSE\n  Mode: {banner}\n  Dashboard: http://{cfg.host}:{cfg.port}\n  Stop trading: create a file named STOP here, or Ctrl+C\n")
    try:
        await engine.run()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
