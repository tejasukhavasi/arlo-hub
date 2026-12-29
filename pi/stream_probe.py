#!/usr/bin/env python3
"""stream_probe.py - can a camera open its RTSP (port 554), and how fast?

Standalone diagnostic for the "live view / snapshot won't start" problem. It
sends the exact prime sequence arlomon uses (quality + UserStreamActive=1)
through the LOCAL base-station API, then polls the camera's RTSP port until it
opens or a deadline passes. This isolates the camera's behaviour from arlomon's
GStreamer pipeline.

    python3 pi/stream_probe.py A6P10773AB0AD           # by serial (IP from base)
    python3 pi/stream_probe.py 172.14.0.90             # or by IP directly
    python3 pi/stream_probe.py A6P10773AB0AD --repeat 5 # prime/poll 5 times

Reports, per run: command-port (4000) reachable, quality/UserStreamActive
results, and whether/when port 554 opened. Run it a few times on a camera that
arlomon can't stream to see if 554 ever opens, or if the camera is wedged.
"""
from __future__ import annotations
import argparse, json, socket, sys, time, urllib.request

BASE_DEFAULT = "http://127.0.0.1:5000"
CMD_PORT, RTSP_PORT = 4000, 554


def post(base, serial, path, body):
    url = f"{base}/device/{serial}/{path}"
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode() or "{}")
    except Exception as e:
        return {"error": str(e)}


def get_json(base, path):
    try:
        with urllib.request.urlopen(f"{base}/{path}", timeout=10) as r:
            return json.loads(r.read().decode() or "null")
    except Exception:
        return None


def resolve_ip(base, token):
    if token.count(".") == 3 and token.replace(".", "").isdigit():
        return token
    dev = get_json(base, "device") or []
    rows = dev if isinstance(dev, list) else dev.get("devices", [])
    for d in rows:
        sn = d.get("serial_number") or d.get("serialNumber") or d.get("sn")
        if sn == token:
            return d.get("ip") or d.get("ip_addr") or d.get("hostname")
    return None


def tcp_open(ip, port, timeout=2.0):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def one_run(base, serial, ip, wait):
    out = {"port4000": tcp_open(ip, CMD_PORT)}
    out["quality"] = post(base, serial, "quality", {"quality": "high"})
    out["userstreamactive"] = post(base, serial, "registerset", {"UserStreamActive": 1})
    t0 = time.monotonic()
    opened_at = None
    while time.monotonic() - t0 < wait:
        if tcp_open(ip, RTSP_PORT, timeout=1.5):
            opened_at = round(time.monotonic() - t0, 1)
            break
        time.sleep(0.5)
    out["port554_open"] = opened_at is not None
    out["port554_open_after_s"] = opened_at
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("target", help="camera serial or IP")
    ap.add_argument("--base", default=BASE_DEFAULT)
    ap.add_argument("--wait", type=float, default=20.0, help="max seconds to wait for 554")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--gap", type=float, default=5.0, help="seconds between repeats")
    ap.add_argument("--stop", action="store_true", help="send UserStreamActive=0 after each run")
    args = ap.parse_args()

    ip = resolve_ip(args.base, args.target)
    if not ip:
        print(f"could not resolve IP for {args.target} (base {args.base} reachable?)",
              file=sys.stderr)
        sys.exit(1)
    serial = args.target if args.target != ip else "?"
    print(f"stream_probe: target={args.target} ip={ip} base={args.base}", flush=True)
    if serial == "?":
        print("(gave an IP, not a serial: can't send prime commands; polling 554 only)",
              flush=True)

    for i in range(1, args.repeat + 1):
        if serial != "?":
            r = one_run(args.base, serial, ip, args.wait)
        else:
            t0 = time.monotonic(); opened = None
            while time.monotonic() - t0 < args.wait:
                if tcp_open(ip, RTSP_PORT, 1.5): opened = round(time.monotonic() - t0, 1); break
                time.sleep(0.5)
            r = {"port4000": tcp_open(ip, CMD_PORT), "port554_open": opened is not None,
                 "port554_open_after_s": opened}
        print(f"run {i}/{args.repeat}: {json.dumps(r)}", flush=True)
        if args.stop and serial != "?":
            post(args.base, serial, "registerset", {"UserStreamActive": 0})
        if i < args.repeat:
            time.sleep(args.gap)


if __name__ == "__main__":
    main()
