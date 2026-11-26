"""HTTP API + static web app + live updates (Server-Sent Events)."""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .config import Config
from .models import Mode
from .service import Monitor

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
COOKIE = "arlomon_token"
OPEN_PATHS = ("/api/login", "/api/health", "/manifest.webmanifest", "/sw.js", "/icon.svg", "/hooks/")


class TokenAuth(BaseHTTPMiddleware):
    """Optional shared-token auth. Remote access should still go over Tailscale;
    this is a second lock so a leaked URL alone isn't enough."""

    def __init__(self, app, token: str | None) -> None:
        super().__init__(app)
        self.token = token

    async def dispatch(self, request: Request, call_next):
        if not self.token:
            return await call_next(request)
        path = request.url.path
        if path in ("/", "/index.html", "/app.js", "/style.css") or path.startswith(OPEN_PATHS):
            return await call_next(request)  # shell loads; it shows the login form
        supplied = request.cookies.get(COOKIE) or request.headers.get("authorization", "").removeprefix("Bearer ")
        if supplied and hmac.compare_digest(supplied, self.token):
            return await call_next(request)
        return JSONResponse({"error": "unauthorized"}, 401)


def create_app(cfg: Config, monitor: Monitor | None = None) -> Starlette:
    mon = monitor or Monitor(cfg)
    store = mon.store

    def with_media(ev: dict) -> dict:
        for k in ("clip", "thumb"):
            ev[f"{k}_url"] = f"/media/{ev[k]}" if ev.get(k) else None
        return ev

    async def health(_):
        return JSONResponse({"ok": True, "mode": mon.mode.value})

    async def login(request: Request):
        body = await request.json()
        token = str(body.get("token", ""))
        if cfg.auth_token and not hmac.compare_digest(token, cfg.auth_token):
            return JSONResponse({"error": "wrong token"}, 401)
        resp = JSONResponse({"ok": True})
        resp.set_cookie(COOKIE, token, max_age=180 * 86400, httponly=True, samesite="strict",
                        secure=cfg.public_url.startswith("https"))
        return resp

    async def cameras(_):
        out = []
        for c in store.list_cameras():
            d = c.to_dict()
            d.pop("stream_url", None)
            t = store.latest_thumb(c.id)
            d["thumb_url"] = f"/media/{t}" if t else None
            out.append(d)
        return JSONResponse(out)

    async def events(request: Request):
        q = request.query_params
        before = float(q["before"]) if q.get("before") else None
        kinds = q["kind"].split(",") if q.get("kind") else None
        rows = store.list_events(q.get("camera"), before, int(q.get("limit", 50)),
                                 q.get("alerts") == "1", kinds)
        return JSONResponse([with_media(e) for e in rows])

    async def event(request: Request):
        ev = store.get_event(request.path_params["id"])
        return JSONResponse(with_media(ev)) if ev else JSONResponse({"error": "not found"}, 404)

    async def signals(request: Request):
        q = request.query_params
        before = float(q["before"]) if q.get("before") else None
        return JSONResponse(store.list_signals(int(q.get("limit", 50)), before))

    async def mode(request: Request):
        if request.method == "PUT":
            body = await request.json()
            try:
                mon.set_mode(Mode(body.get("mode")))
            except ValueError:
                return JSONResponse({"error": "mode must be away, home or disarmed"}, 400)
        return JSONResponse({"mode": mon.mode.value})

    async def live(request: Request):
        q = mon.bus.subscribe("live")

        async def gen():
            try:
                yield f"data: {json.dumps({'type': 'hello', 'mode': mon.mode.value})}\n\n"
                while True:
                    try:
                        item = await asyncio.wait_for(q.get(), 20)
                        if item.get("type") == "event":
                            item = {**item, "event": with_media(dict(item["event"]))}
                        yield f"data: {json.dumps(item)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                    if await request.is_disconnected():
                        break
            finally:
                mon.bus.unsubscribe("live", q)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    async def index(_):
        return FileResponse(WEB_DIR / "index.html")

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        await mon.start()
        try:
            yield
        finally:
            await mon.stop()

    routes = [
        Route("/api/health", health),
        Route("/api/login", login, methods=["POST"]),
        Route("/api/cameras", cameras),
        Route("/api/events", events),
        Route("/api/events/{id}", event),
        Route("/api/signals", signals),
        Route("/api/mode", mode, methods=["GET", "PUT"]),
        Route("/api/live", live),
        Mount("/hooks", routes=mon.source.routes()),
        Mount("/media", StaticFiles(directory=store.media_dir), name="media"),
        Route("/", index),
        Mount("/", StaticFiles(directory=WEB_DIR), name="web"),
    ]
    app = Starlette(routes=routes, lifespan=lifespan,
                    middleware=[Middleware(TokenAuth, token=cfg.auth_token)])
    app.state.monitor = mon
    return app
