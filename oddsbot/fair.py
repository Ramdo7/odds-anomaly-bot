"""Fair-probability maths.

Two ways to remove a bookmaker's margin:

* Two-way markets (over/under at the same line): normalise both implied
  probabilities so they add up to 1.
* One-sided ladders ("1+", "2+", "3+" … for a player): fit a Poisson
  distribution plus a multiplicative margin to the whole ladder, then read the fair
  probability from the fitted curve.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import median
from typing import Iterable, Optional

P_MIN, P_MAX = 0.02, 0.98
_LAMBDA_GRID = [0.05 * (1.025 ** i) for i in range(280)]   # 0.05 … ~50


def implied(odds: float) -> float:
    return 1.0 / odds


def devig_two_way(odds_over: float, odds_under: float) -> float:
    """Fair probability of the over side of a two-way market."""
    po, pu = implied(odds_over), implied(odds_under)
    return po / (po + pu)


def poisson_sf(k: int, lam: float) -> float:
    """P(X >= k) for X ~ Poisson(lam)."""
    if k <= 0:
        return 1.0
    term = math.exp(-lam)
    cdf = term
    for i in range(1, k):
        term *= lam / i
        cdf += term
    return max(0.0, 1.0 - cdf)


def _logit(p: float) -> float:
    p = min(P_MAX, max(P_MIN, p))
    return math.log(p / (1 - p))


@dataclass
class LadderPoint:
    k: int            # threshold: count >= k wins
    p: float          # observed probability (fair if two-way, implied otherwise)
    fair: bool        # True when the margin was already removed


@dataclass
class LadderFit:
    lam: float
    margin: float     # multiplicative margin of one-sided prices (1.06 = 6 %)
    rmse: float       # error in logit units
    n: int

    def p_at_least(self, k: int) -> float:
        return poisson_sf(k, self.lam)


def fit_ladder(points: Iterable[LadderPoint], min_margin: float = 1.0) -> Optional[LadderFit]:
    """Fit Poisson(lam) and a margin to a ladder of probabilities.

    Needs at least two distinct thresholds; returns None otherwise.
    min_margin is a floor for the margin of one-sided prices: bookmakers always
    charge one, and a fit that finds none makes their prices look fair.
    """
    pts = [pt for pt in points if 0 < pt.p < 1]
    if len({pt.k for pt in pts}) < 2:
        return None
    best: Optional[LadderFit] = None
    for lam in _LAMBDA_GRID:
        model = [poisson_sf(pt.k, lam) for pt in pts]
        ratios = [pt.p / m for pt, m in zip(pts, model) if not pt.fair and m > 1e-4]
        margin = min(1.5, max(min_margin, median(ratios))) if ratios else 1.0
        err = 0.0
        for pt, m in zip(pts, model):
            pred = min(0.995, m * (1.0 if pt.fair else margin))
            err += (_logit(pt.p) - _logit(pred)) ** 2
        rmse = math.sqrt(err / len(pts))
        if best is None or rmse < best.rmse:
            best = LadderFit(lam=lam, margin=margin, rmse=rmse, n=len(pts))
    return best


def expected_value(odds: float, p: float) -> float:
    return odds * p - 1.0
