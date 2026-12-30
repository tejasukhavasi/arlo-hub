"""Stopping the service must not hang on a connected browser."""
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_sigterm_exits_promptly_with_live_client_connected(tmp_path):
    """Regression: the open /api/live event stream never ends, so shutdown waited
    until systemd SIGKILLed us after 90s, skipping the clean camera teardown."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({
        "server": {"host": "127.0.0.1", "port": port},
        "storage": {"data_dir": str(tmp_path / "data")},
        "source": {"type": "simulated", "interval": 0}}))
    out = (tmp_path / "out.log").open("w+")
    proc = subprocess.Popen([sys.executable, "-m", "arlomon", "--config", str(cfg)],
                            cwd=ROOT, stdout=out, stderr=subprocess.STDOUT,
                            env={**os.environ, "PYTHONPATH": str(ROOT)})
    try:
        client = None
        deadline = time.monotonic() + 20
        while client is None:
            try:
                client = urllib.request.urlopen(f"http://127.0.0.1:{port}/api/live", timeout=20)
            except OSError:
                assert proc.poll() is None and time.monotonic() < deadline, "server did not start"
                time.sleep(0.2)
        assert b"hello" in client.readline()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=15)            # raises if shutdown hangs
        out.seek(0)
        # The app's own cleanup (camera teardown, HomeKit, store) must still run.
        assert "Application shutdown complete" in out.read()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        out.close()
