"""Local web dashboard. Open http://127.0.0.1:8080 while the bot runs."""
from __future__ import annotations

from pathlib import Path

from aiohttp import web

from .engine import Engine

WEB = Path(__file__).resolve().parent.parent / "web"


def make_app(engine: Engine) -> web.Application:
    app = web.Application()

    async def index(_):
        return web.FileResponse(WEB / "index.html")

    async def state(_):
        return web.json_response(await engine.state())

    async def pause(_):
        engine.paused = True
        return web.json_response({"paused": True})

    async def resume(_):
        engine.paused = False
        if engine.risk:
            engine.risk.resume()
        return web.json_response({"paused": False})

    app.router.add_get("/", index)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/pause", pause)
    app.router.add_post("/api/resume", resume)
    return app
