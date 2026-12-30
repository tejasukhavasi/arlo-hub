#!/usr/bin/env python3
"""arlomon healer -- Phase 1: OBSERVE ONLY.

Polls the app's /api/healthz endpoint, detects state transitions, logs them,
notifies via ntfy, and appends an incident record. It takes NO corrective
action in this phase: it is here to prove detection and build trust before we
let anything restart services or power-cycle hardware.

Design notes:
  * Stdlib only. The healer is the watchdog, so it must keep working even if
    arlomon's own dependencies are broken. It does not import the arlomon
    package; it reads config.yaml directly (PyYAML if present, else CLI/env).
  * Edge-triggered. It notifies when a condition STARTS or CLEARS, not on every
    poll, so a persistent problem pages you once, not every 30 seconds.
  * A kill switch (AUTOPILOT_OFF file) is honored for future action phases;
    observing and notifying continue regardless.

Usage:
  python3 pi/healer.py                 # continuous, 30s interval
  python3 pi/healer.py --once          # single cycle (for cron/systemd timer or a test)
  python3 pi/healer.py --interval 15 --url http://127.0.0.1:8080/api/healthz
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
import urllib.request
from pathlib import Path

log = logging.getLogger("healer")

REPO = Path(__file__).resolve().parent.parent
DEFAULT_HEALTHZ = "http://127.0.0.1:8080/api/healthz"
KILL_SWITCH = REPO / "AUTOPILOT_OFF"


# ---- config -----------------------------------------------------------------

def load_settings(args) -> dict:
    """CLI/env first, then fill gaps from config.yaml if we can read it."""
    s = {
        "healthz_url": args.url or os.environ.get("HEALER_URL") or DEFAULT_HEALTHZ,
        "ntfy_url": os.environ.get("NTFY_URL"),
        "ntfy_topic": os.environ.get("NTFY_TOPIC", "arlo-monitor"),
        "ntfy_token": os.environ.get("NTFY_TOKEN"),
        "auth_token": os.environ.get("ARLOMON_TOKEN"),
    }
    cfg_path = Path(args.config) if args.config else REPO / "config.yaml"
    try:
        import yaml  # optional; healer still runs without it
        raw = yaml.safe_load(cfg_path.read_text()) or {}
        ntfy = raw.get("ntfy") or {}
        s["ntfy_url"] = s["ntfy_url"] or ntfy.get("url")
        if ntfy.get("topic"):
            s["ntfy_topic"] = ntfy["topic"]
        s["ntfy_token"] = s["ntfy_token"] or ntfy.get("token")
        s["auth_token"] = s["auth_token"] or (raw.get("server") or {}).get("auth_token")
        port = (raw.get("server") or {}).get("port")
        if port and not (args.url or os.environ.get("HEALER_URL")):
            s["healthz_url"] = f"http://127.0.0.1:{int(port)}/api/healthz"
    except Exception as e:  # missing file, missing yaml, bad yaml -- all non-fatal
        log.debug("config.yaml not read (%s); using CLI/env defaults", e)
    return s


# ---- probing ----------------------------------------------------------------

def fetch_health(url: str, token: str | None, timeout: float = 5.0) -> dict | None:
    """Return the parsed /healthz JSON, or None if the app is unreachable."""
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        log.warning("healthz unreachable: %s", e)
        return None


def conditions(health: dict | None) -> dict[str, str]:
    """Map the health snapshot to the set of currently-bad conditions.
    key -> human message. An empty dict means everything is nominal."""
    if health is None:
        return {"app_unreachable": "arlomon is not responding on /api/healthz"}

    bad: dict[str, str] = {}
    for name, ok in (health.get("checks") or {}).items():
        if name == "app":
            continue
        if ok is False:
            bad[f"check:{name}"] = _check_message(name, health)
    for c in health.get("cameras") or []:
        cid = c.get("id", "?")
        label = c.get("name") or cid
        if c.get("stale"):
            age = c.get("last_seen_age_s")
            bad[f"camera_stale:{cid}"] = (
                f"{label} has not been seen"
                + (f" for {int(age // 60)} min" if age else "") + " (possible wedge/offline)")
        batt = c.get("battery")
        if isinstance(batt, (int, float)) and batt <= 20:
            bad[f"camera_low_battery:{cid}"] = f"{label} battery is {batt}%"
    return bad


def _check_message(name: str, health: dict) -> str:
    if name == "cam_api":
        return "base station API (arlo-cam-api) is not accepting connections on :5000"
    if name == "disk_ok":
        free = (health.get("disk") or {}).get("free_gb")
        return f"disk low on free space ({free} GB free)"
    if name == "temp_ok":
        return f"CPU temperature high ({health.get('cpu_temp_c')} C -- Pi may throttle)"
    if name == "cameras_fresh":
        return "one or more cameras have gone stale"
    return f"health check '{name}' failing"


# ---- notify + record --------------------------------------------------------

def ntfy(settings: dict, title: str, message: str, priority: str = "default",
         tags: str = "") -> None:
    url = settings.get("ntfy_url")
    if not url:
        return
    endpoint = f"{url.rstrip('/')}/{settings['ntfy_topic']}"
    req = urllib.request.Request(endpoint, data=message.encode(), method="POST")
    req.add_header("Title", title)
    req.add_header("Priority", priority)
    if tags:
        req.add_header("Tags", tags)
    if settings.get("ntfy_token"):
        req.add_header("Authorization", f"Bearer {settings['ntfy_token']}")
    try:
        urllib.request.urlopen(req, timeout=5)
    except Exception as e:
        log.warning("ntfy send failed: %s", e)


def record_incident(rec: dict) -> None:
    path = REPO / "data" / "incidents.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception as e:
        log.warning("could not write incident: %s", e)


# ---- loop -------------------------------------------------------------------

def cycle(settings: dict, prev_bad: dict[str, str]) -> dict[str, str]:
    """One observe step. Returns the new bad-condition set."""
    health = fetch_health(settings["healthz_url"], settings.get("auth_token"))
    now = conditions(health)
    autopilot_off = KILL_SWITCH.exists()  # informational in Phase 1

    started = set(now) - set(prev_bad)
    cleared = set(prev_bad) - set(now)

    for key in sorted(started):
        msg = now[key]
        log.warning("ENTER %s: %s", key, msg)
        ntfy(settings, "arlo hub: problem detected", msg, priority="high", tags="warning")
        record_incident({"ts": time.time(), "event": "enter", "condition": key,
                         "detail": msg, "autopilot_off": autopilot_off,
                         "ok": bool(health and health.get("ok"))})
    for key in sorted(cleared):
        log.info("CLEAR %s", key)
        ntfy(settings, "arlo hub: recovered", f"{key} cleared", tags="white_check_mark")
        record_incident({"ts": time.time(), "event": "clear", "condition": key,
                         "detail": prev_bad[key]})

    if not started and not cleared:
        state = "nominal" if not now else f"{len(now)} condition(s) ongoing"
        log.info("health: %s", state)
    return now


def main() -> None:
    ap = argparse.ArgumentParser(description="arlomon observe-only healer")
    ap.add_argument("--url", help="healthz URL (default from config.yaml port or :8080)")
    ap.add_argument("--config", help="path to config.yaml (default: repo config.yaml)")
    ap.add_argument("--interval", type=float, default=30.0, help="seconds between polls")
    ap.add_argument("--once", action="store_true", help="run a single cycle and exit")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s")
    settings = load_settings(args)
    log.info("healer starting (observe-only); polling %s every %ss",
             settings["healthz_url"], args.interval)

    prev: dict[str, str] = {}
    if args.once:
        cycle(settings, prev)
        return
    while True:
        try:
            prev = cycle(settings, prev)
        except Exception:
            log.exception("healer cycle error")
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
