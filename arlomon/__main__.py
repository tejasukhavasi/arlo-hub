"""Run the server:  python -m arlomon --config config.yaml"""
from __future__ import annotations

import argparse
import logging

import uvicorn

from .api import create_app
from .config import load_config


def main() -> None:
    ap = argparse.ArgumentParser(description="Local Arlo security monitor")
    ap.add_argument("--config", "-c", default="config.yaml")
    ap.add_argument("--log-level", default="info")
    args = ap.parse_args()
    logging.basicConfig(level=args.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(args.config)
    app = create_app(cfg)
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level=args.log_level)


if __name__ == "__main__":
    main()
