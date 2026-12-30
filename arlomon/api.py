"""HTTP API + static web app + live updates (Server-Sent Events)."""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles

from .config import Config
from .logs import RING
from .models import Mode
from .service import Monitor
from .talk import talk_endpoint

HLS_TYPES = {".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t"}
log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
COOKIE = "arlomon_token"
OPEN_PATHS = ("/api/login", "/api/health", "/api/healthz", "/manifest.webmanifest", "/sw.js", "/icon.svg", "/hooks/")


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

    async def healthz(_):
        """Detailed, side-effect-free health for the healer daemon."""
        return JSONResponse(await mon.health_snapshot())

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
            t, t_ts = store.latest_thumb_info(c.id)
            d["thumb_url"] = f"/media/{t}" if t else None
            d["thumb_ts"] = t_ts
            snap, s_ts = store.snapshot_info(c.id)
            # Cache-bust: snapshots overwrite a stable per-camera filename, so
            # without ?t= a reload would serve the browser's cached old image.
            d["snapshot_url"] = f"/media/{snap}?t={int(s_ts or 0)}" if snap else None
            d["snapshot_ts"] = s_ts
            d["enabled"] = not store.camera_disabled(c.id)
            caps = (c.extra or {}).get("capabilities") or []
            d["can_talk"] = mon.cfg.audio.talk_enabled and (
                not caps or "Speaker" in caps)
            d["can_live"] = bool(mon.live and mon.live.available)
            d["charging"] = (c.extra or {}).get("charging")
            ka = mon.keepalive.tuners.get(c.id)
            d["reachable"] = ka.reachable if ka else None
            d["keepalive_interval"] = round(ka.interval, 0) if ka else None
            out.append(d)
        return JSONResponse(out)

    async def update_camera(request: Request):
        cid = request.path_params["id"]
        if not store.get_camera(cid):
            return JSONResponse({"error": "unknown camera"}, 404)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if "name" in body:
            store.set_camera_name(cid, body.get("name"))
        if "enabled" in body:
            store.set_camera_disabled(cid, not bool(body.get("enabled")))
        cam = store.get_camera(cid)
        d = cam.to_dict(); d.pop("stream_url", None)
        d["enabled"] = not store.camera_disabled(cid)
        mon.bus.publish("live", {"type": "camera", "camera": d})
        return JSONResponse({"ok": True, "name": cam.name, "enabled": d["enabled"]})

    async def live_start(request: Request):
        cid = request.path_params["id"]
        if not mon.live:
            return JSONResponse({"error": "live view is disabled"}, 503)
        if not store.get_camera(cid):
            return JSONResponse({"error": "unknown camera"}, 404)
        # Fast-fail if the camera is a battery cam that has deep-slept: it is
        # unreachable until PIR motion wakes it, so don't spin for 15s.
        if await mon.source_reachable(cid) is False:
            return JSONResponse(
                {"error": "camera asleep", "reachable": False,
                 "detail": "Battery camera is in deep sleep and unreachable. "
                           "Trigger motion in front of it to wake it, then retry."},
                503)
        info = await mon.live.ensure(cid)
        if not info:
            return JSONResponse({"error": "could not start live view"}, 502)
        return JSONResponse(info)

    async def live_stop(request: Request):
        if mon.live:
            await mon.live.stop(request.path_params["id"])
        return JSONResponse({"ok": True})

    async def live_file(request: Request):
        if not mon.live:
            return JSONResponse({"error": "disabled"}, 404)
        cid, name = request.path_params["id"], request.path_params["file"]
        if "/" in name or ".." in name or "\\" in name:
            return JSONResponse({"error": "bad path"}, 400)
        path = (mon.live.root / cid / name).resolve()
        if mon.live.root.resolve() not in path.parents or not path.is_file():
            return JSONResponse({"error": "not found"}, 404)
        media = HLS_TYPES.get(path.suffix, "application/octet-stream")
        return FileResponse(path, media_type=media, headers={"Cache-Control": "no-cache"})

    async def logs(request: Request):
        level = request.query_params.get("level", "INFO")
        try:
            limit = min(500, max(1, int(request.query_params.get("limit", 200))))
        except (TypeError, ValueError):
            limit = 200
        return JSONResponse(RING.records(level, limit))

    async def keepalive(request: Request):
        if request.method == "POST":
            try:
                body = await request.json()
            except Exception:
                body = {}
            allowed = {"policy", "min_interval", "max_interval", "step", "grow_after"}
            params = {k: body[k] for k in allowed if k in body}
            if "policy" in params and params["policy"] not in ("off", "charging", "all"):
                return JSONResponse({"error": "policy must be off|charging|all"}, 400)
            mon.keepalive.set_params(**params)
            log.info("keepalive: params updated -> %s", {k: getattr(mon.keepalive, k)
                     for k in ("policy", "min_interval", "max_interval", "step", "grow_after")})
        return JSONResponse(mon.keepalive.stats())

    async def snapshot(request: Request):
        cid = request.path_params["id"]
        if not store.get_camera(cid):
            return JSONResponse({"error": "unknown camera"}, 404)
        url = await mon.snapshot(cid)
        if not url:
            return JSONResponse({"error": "no snapshot (camera asleep or offline)"}, 502)
        return JSONResponse({"snapshot_url": url})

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
        Route("/api/healthz", healthz),
        Route("/api/login", login, methods=["POST"]),
        Route("/api/cameras", cameras),
        Route("/api/cameras/{id}", update_camera, methods=["PUT"]),
        Route("/api/cameras/{id}/live", live_start, methods=["POST"]),
        Route("/api/cameras/{id}/live", live_stop, methods=["DELETE"]),
        Route("/api/cameras/{id}/snapshot", snapshot, methods=["POST"]),
        WebSocketRoute("/api/cameras/{id}/talk",
                       talk_endpoint(mon.source, mon.cfg.audio.talk_enabled)),
        Route("/api/events", events),
        Route("/api/events/{id}", event),
        Route("/api/signals", signals),
        Route("/api/mode", mode, methods=["GET", "PUT"]),
        Route("/api/logs", logs),
        Route("/api/keepalive", keepalive, methods=["GET", "POST"]),
        Route("/api/live", live),
        Route("/live/{id}/{file}", live_file),
        Mount("/hooks", routes=mon.source.routes()),
        Mount("/media", StaticFiles(directory=store.media_dir), name="media"),
        Route("/", index),
        Mount("/", StaticFiles(directory=WEB_DIR), name="web"),
    ]
    app = Starlette(routes=routes, lifespan=lifespan,
                    middleware=[Middleware(TokenAuth, token=cfg.auth_token)])
    app.state.monitor = mon
    return app
