"""Recalibration: correct the model's probabilities with its own track record.

The backtest shows, e.g., that when the model says 85 % for a player, 80 % happens. A two-number
correction per market (Platt scaling: p' = sigmoid(a + b * logit(p))) is fitted on the backtest:
b < 1 pulls over-confident probabilities toward 50 %, a shifts them up or down.

It is checked honestly before being trusted: fitted on the first half of the past matches and
scored on the second half. If it does not help there, it is not used for that market.
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path

MIN_LINES = 1500          # below this a market uses its group's (equipos / jugadores) correction


def _sigmoid(x: float) -> float:
    return 1 / (1 + math.exp(-x)) if x > -40 else 0.0


def _logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def fit_platt(bins: dict) -> tuple[float, float]:
    """bins: {logit rounded to 0.05: [n, hits]} -> (a, b) by Newton's method on the log loss."""
    a, b = 0.0, 1.0
    data = [(x, n, y) for x, (n, y) in bins.items() if n]
    for _ in range(50):
        ga = gb = haa = hab = hbb = 0.0
        for x, n, y in data:
            p = _sigmoid(a + b * x)
            r = n * p - y
            w = n * p * (1 - p)
            ga += r
            gb += r * x
            haa += w
            hab += w * x
            hbb += w * x * x
        det = haa * hbb - hab * hab
        if det <= 1e-12:
            break
        da = (hbb * ga - hab * gb) / det
        db = (haa * gb - hab * ga) / det
        a, b = a - da, b - db
        if abs(da) < 1e-7 and abs(db) < 1e-7:
            break
    return a, b


def log_loss(bins: dict, a: float = 0.0, b: float = 1.0) -> float:
    n_tot = loss = 0.0
    for x, (n, y) in bins.items():
        p = min(max(_sigmoid(a + b * x), 1e-4), 1 - 1e-4)
        loss -= y * math.log(p) + (n - y) * math.log(1 - p)
        n_tot += n
    return loss / n_tot if n_tot else float("nan")


def merge(*dicts) -> dict:
    out: dict = {}
    for d in dicts:
        for x, (n, y) in d.items():
            cur = out.setdefault(x, [0, 0])
            cur[0] += n
            cur[1] += y
    return out


class Calibration:
    def __init__(self, params: dict | None = None, fitted_at: float = 0.0, notes: list | None = None):
        self.params = params or {}          # "jugadores|shots" or "jugadores|*" -> [a, b]
        self.fitted_at = fitted_at
        self.notes = notes or []

    def apply(self, kind: str, stat: str, p: float) -> float:
        ab = self.params.get(f"{kind}|{stat}") or self.params.get(f"{kind}|*")
        if not ab:
            return p
        return min(max(_sigmoid(ab[0] + ab[1] * _logit(p)), 1e-4), 1 - 1e-4)

    # ------------------------------------------------------------ fitting
    @classmethod
    def fit(cls, report) -> "Calibration":
        """report.bins[(period, kind, stat)] = {logit bin: [n, hits]} (period 0 = older half)."""
        params, notes = {}, []
        groups: dict = {}
        for (period, kind, stat), b in report.bins.items():
            groups.setdefault((kind, stat), {})[period] = b
        for kind in sorted({k for k, _ in groups}):
            stats = sorted(s for k, s in groups if k == kind)
            first = merge(*(groups[(kind, s)].get(0, {}) for s in stats))
            second = merge(*(groups[(kind, s)].get(1, {}) for s in stats))
            keys = [(f"{kind}|*", first, second)]
            keys += [(f"{kind}|{s}", groups[(kind, s)].get(0, {}), groups[(kind, s)].get(1, {})) for s in stats]
            for key, old, new in keys:
                n_old = sum(n for n, _ in old.values())
                if n_old < MIN_LINES or not new:
                    continue
                a, b = fit_platt(old)
                before, after = log_loss(new), log_loss(new, a, b)
                if after < before:                    # it must help on matches it did not see
                    full = fit_platt(merge(old, new))
                    params[key] = [round(full[0], 4), round(full[1], 4)]
                    notes.append(f"{key}: {before:.4f} → {after:.4f} (a={full[0]:+.3f}, b={full[1]:.3f})")
                else:
                    notes.append(f"{key}: no mejora ({before:.4f} → {after:.4f}), sin corrección")
        return cls(params, time.time(), notes)

    # ------------------------------------------------------------ storage
    def save(self, path: str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps({"fitted_at": self.fitted_at, "params": self.params,
                                          "notes": self.notes}, indent=1, ensure_ascii=False))

    @classmethod
    def load(cls, path: str) -> "Calibration | None":
        try:
            d = json.loads(Path(path).read_text())
        except (OSError, ValueError):
            return None
        return cls(d.get("params") or {}, d.get("fitted_at", 0.0), d.get("notes") or [])
