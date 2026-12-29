#!/usr/bin/env python3
"""link_probe.py - diagnose battery-camera deep-sleep at the WiFi layer.

Standalone, read-only investigation tool. Run it on the Pi (as root, so it can
read the AP's station table). Every few seconds it records, per camera:

  * associated?  - present in `iw dev <iface> station dump` (gone = disassociated)
  * inactive_ms  - how long since the AP last heard a frame from it
  * signal_dbm   - last signal level
  * wmm          - whether WMM/WME is negotiated (needed for 802.11 power-save)
  * powersave    - PS flag if the driver reports it
  * reachable4000 - can we open a TCP connection to the camera's command port

The whole point is to catch a camera going to sleep and see WHICH layer fails
first: does it vanish from the station table (DISASSOCIATION - an AP-config
problem we can fix in hostapd), or does it stay associated while port 4000 goes
dark (SoC asleep - wake-on-WLAN territory)?

It writes JSONL to arlomon's served media dir when it can find it
(so the log is readable at http://<hub>:8080/media/diag/linkprobe.jsonl),
otherwise to ~/arlo-link-probe.jsonl. It also prints a compact line per cycle
and shouts when a camera associates/disassociates or changes reachability.

Usage:
    sudo python3 pi/link_probe.py [--iface wlan0] [--interval 10]
    # leave it running (e.g. nohup) while a camera goes idle.

It changes nothing on the Pi or the cameras.
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

CMD_PORT = 4000


def sh(*args: str) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return ""


def parse_station_dump(text: str) -> dict[str, dict]:
    """Parse `iw dev X station dump` into {mac: {fields}}."""
    stations: dict[str, dict] = {}
    cur: dict | None = None
    for line in text.splitlines():
        m = re.match(r"Station ([0-9a-f:]{17})", line.strip(), re.I)
        if m:
            cur = {}
            stations[m.group(1).lower()] = cur
            continue
        if cur is None:
            continue
        if ":" not in line:
            continue
        k, _, v = line.strip().partition(":")
        k = k.strip().lower()
        v = v.strip()
        if k == "inactive time":
            cur["inactive_ms"] = int(re.sub(r"[^0-9]", "", v) or 0)
        elif k == "signal":
            mm = re.search(r"-?\d+", v)
            cur["signal_dbm"] = int(mm.group()) if mm else None
        elif k in ("wmm/wme", "wmm"):
            cur["wmm"] = v.lower().startswith("y")
        elif k == "power save":
            cur["powersave"] = v.lower().startswith("y")
        elif k == "authorized":
            cur["authorized"] = v.lower().startswith("y")
        elif k == "connected time":
            cur["connected_s"] = int(re.sub(r"[^0-9]", "", v) or 0)
        elif k == "rx bytes":
            cur["rx_bytes"] = int(re.sub(r"[^0-9]", "", v) or 0)
        elif k == "tx bytes":
            cur["tx_bytes"] = int(re.sub(r"[^0-9]", "", v) or 0)
    return stations


def lease_map() -> dict[str, str]:
    """mac -> ip from the dnsmasq lease file (survives idle; ARP doesn't)."""
    out: dict[str, str] = {}
    for path in ("/var/lib/misc/dnsmasq.leases", "/var/lib/dnsmasq/dnsmasq.leases"):
        try:
            for line in Path(path).read_text().splitlines():
                parts = line.split()
                if len(parts) >= 3 and ":" in parts[1]:
                    out[parts[1].lower()] = parts[2]
        except OSError:
            pass
    return out


def neigh_map(iface: str) -> dict[str, str]:
    """mac -> ip, preferring dnsmasq leases and falling back to the ARP table."""
    out = lease_map()
    for line in sh("ip", "-4", "neigh", "show", "dev", iface).splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1] == "lladdr":
            out.setdefault(parts[2].lower(), parts[0])
    return out


def tcp_open(ip: str, port: int, timeout: float = 2.5) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def find_out_path() -> Path:
    # Search the invoking user's home and any /home/* (we often run as root but
    # arlomon's served data dir lives under the normal user).
    roots = [Path.home()] + sorted(Path("/home").glob("*")) if Path("/home").is_dir() else [Path.home()]
    for home in roots:
        for d in (home / "arlo-data", home / "arlo-monitor" / "data"):
            if (d / "arlomon.db").exists():
                p = d / "media" / "diag"
                try:
                    p.mkdir(parents=True, exist_ok=True)
                    return p / "linkprobe.jsonl"
                except OSError:
                    pass
    return Path.home() / "arlo-link-probe.jsonl"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iface", default="wlan0")
    ap.add_argument("--interval", type=float, default=10.0)
    ap.add_argument("--out", default=None)
    ap.add_argument("--passive", action="store_true",
                    help="read the station table only; never TCP-probe port 4000 "
                         "(avoids keeping cameras awake - use for natural-sleep soak)")
    args = ap.parse_args()

    out = Path(args.out) if args.out else find_out_path()
    out.parent.mkdir(parents=True, exist_ok=True)
    print(f"link_probe: iface={args.iface} interval={args.interval}s "
          f"mode={'PASSIVE (no port-4000 probe)' if args.passive else 'active'} -> {out}",
          flush=True)
    if "Station" not in sh("iw", "dev", args.iface, "station", "dump") and not sh(
            "iw", "dev", args.iface, "info"):
        print(f"!! '{args.iface}' has no station info - is this the AP interface, and "
              f"are you root?", file=sys.stderr, flush=True)

    prev: dict[str, dict] = {}
    with out.open("a") as fh:
        while True:
            now = time.time()
            stations = parse_station_dump(sh("iw", "dev", args.iface, "station", "dump"))
            macs = neigh_map(args.iface)
            cams = []
            for mac, st in stations.items():
                ip = macs.get(mac)
                reach = None if args.passive else (tcp_open(ip, CMD_PORT) if ip else None)
                rec = {"mac": mac, "ip": ip, "associated": True,
                       "inactive_ms": st.get("inactive_ms"),
                       "signal_dbm": st.get("signal_dbm"),
                       "wmm": st.get("wmm"), "powersave": st.get("powersave"),
                       "reachable4000": reach}
                cams.append(rec)
                # shout on meaningful transitions
                p = prev.get(mac)
                if p is None:
                    print(f"  + {mac} ({ip}) ASSOCIATED  wmm={st.get('wmm')} "
                          f"reach={reach}", flush=True)
                elif p.get("reachable4000") != reach:
                    print(f"  ~ {mac} ({ip}) reachable4000 {p.get('reachable4000')}"
                          f" -> {reach}  inactive={st.get('inactive_ms')}ms", flush=True)
            # cameras that disappeared from the table = disassociated
            for mac, p in prev.items():
                if mac not in stations:
                    print(f"  - {mac} ({p.get('ip')}) DISASSOCIATED "
                          f"(last inactive={p.get('inactive_ms')}ms, "
                          f"last reach={p.get('reachable4000')})", flush=True)
            line = {"ts": round(now, 1), "n_assoc": len(stations), "cams": cams}
            fh.write(json.dumps(line) + "\n")
            fh.flush()
            def rch(v):
                return "R" if v is True else ("x" if v is False else "?")
            summary = " ".join(
                f"{c['ip'] or c['mac'][-5:]}:A{rch(c['reachable4000'])}"
                f"wmm{'1' if c['wmm'] else '0'}/{c['inactive_ms']}ms"
                for c in cams) or "(no stations associated)"
            print(f"[{time.strftime('%H:%M:%S')}] assoc={len(stations)} {summary}", flush=True)
            prev = {m: dict(s, reachable4000=next(
                (c["reachable4000"] for c in cams if c["mac"] == m), None))
                for m, s in stations.items()}
            time.sleep(args.interval)


if __name__ == "__main__":
    main()
