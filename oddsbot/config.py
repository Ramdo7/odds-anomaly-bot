"""Load config.yaml and environment variables."""
from __future__ import annotations

import os
from pathlib import Path

import yaml


def load_dotenv(path: str = ".env") -> None:
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load_config(path: str = "config.yaml") -> dict:
    cfg = yaml.safe_load(Path(path).read_text()) or {}
    cfg.setdefault("poll_seconds", 180)
    cfg.setdefault("lookahead_hours", 168)
    cfg.setdefault("sources", {"codere": True, "paf": True, "winamax": True, "bwin": True,
                              "oddschecker": True})
    cfg.setdefault("db_path", os.environ.get("DB_PATH", "data/picks.sqlite"))
    if "leagues" not in cfg:                      # older config.yaml with a single "league:"
        cfg["leagues"] = [cfg.get("league") or {"name": "LaLiga", "espn": "esp.1"}]
    return cfg
