"""Run the server:  python -m arlomon --config config.yaml"""
from __future__ import annotations

import argparse
import logging

import uvicorn

from .api import create_app
from .config import load_config
from .logs import setup_logging

# An open browser tab holds /api/live forever, so waiting for connections to
# close without a limit ends in systemd's SIGKILL and skips camera teardown.
SHUTDOWN_GRACE_SECONDS = 5


def main() -> None:
    ap = argparse.ArgumentParser(description="Local Arlo security monitor")
    ap.add_argument("--config", "-c", default="config.yaml")
    ap.add_argument("--log-level", default="info")
    args = ap.parse_args()
    cfg = load_config(args.config)
    logfile = setup_logging(cfg.data_dir, args.log_level)
    if logfile:
        logging.getLogger(__name__).info("logging to %s", logfile)
    app = create_app(cfg)
    # log_config=None: let our root handlers (file + ring buffer) capture uvicorn too.
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level=args.log_level, log_config=None,
                timeout_graceful_shutdown=SHUTDOWN_GRACE_SECONDS)


if __name__ == "__main__":
    main()
