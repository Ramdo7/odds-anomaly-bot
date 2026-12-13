"""Load config.yaml and environment variables."""
from __future__ import annotations

import os
from dataclasses import fields
from pathlib import Path

import yaml

from .detector import Thresholds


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
    cfg.setdefault("lookahead_hours", 48)
    cfg.setdefault("sources", {"codere": True, "paf": True, "winamax": True, "bwin": True})
    cfg.setdefault("db_path", os.environ.get("DB_PATH", "data/oddsbot.sqlite"))
    known = {f.name for f in fields(Thresholds)}
    cfg["thresholds_obj"] = Thresholds(**{k: v for k, v in (cfg.get("thresholds") or {}).items()
                                           if k in known})
    return cfg
