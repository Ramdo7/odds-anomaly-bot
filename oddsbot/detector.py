"""Find prices that pay much more than the fair probability given by other bookmakers."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

from .fair import LadderFit, LadderPoint, devig_two_way, expected_value, fit_ladder, implied
from .models import OVER, UNDER, Quote

VALUE = "valor"
ERROR = "error"


@dataclass
class Thresholds:
    value_ev: float = 0.12          # +12 % against EVERY other source (2+ of them)
    value_ev_single: float = 0.25   # needed when only one other source has the market
    error_ev: float = 0.60          # "probable error"
    max_odds: float = 12.0
    min_prob: float = 0.08
    max_fit_rmse: float = 0.45      # logit units; worse ladders are ignored
    default_margin: float = 1.07    # used for a lone one-sided price
    min_margin: float = 1.05        # floor for the fitted margin of one-sided ladders


@dataclass
class SourceView:
    """What one bookmaker group says about one market (match + stat + subject)."""
    group: str
    sources: set = field(default_factory=set)
    two_way: dict = field(default_factory=dict)    # line -> fair p(over)
    one_sided: dict = field(default_factory=dict)  # line -> implied p(over)
    prices: dict = field(default_factory=dict)     # (line, side) -> odds
    fit: Optional[LadderFit] = None

    def build(self, th: "Thresholds") -> None:
        pts = [LadderPoint(int(round(l + 0.5)), p, True) for l, p in self.two_way.items()]
        pts += [LadderPoint(int(round(l + 0.5)), p, False) for l, p in self.one_sided.items()
                if l not in self.two_way]
        self.fit = fit_ladder(pts, min_margin=th.min_margin)

    def p_over(self, line: float, th: Thresholds) -> Optional[float]:
        if line in self.two_way:
            return self.two_way[line]
        if line in self.one_sided:
            margin = self.fit.margin if self.fit and self.fit.rmse <= th.max_fit_rmse else th.default_margin
            return min(0.99, self.one_sided[line] / margin)
        if self.fit and self.fit.rmse <= th.max_fit_rmse:
            known = sorted(set(self.two_way) | set(self.one_sided))
            # only interpolate / extrapolate one step beyond what the source prices
            if known and known[0] - 1 <= line <= known[-1] + 1:
                return self.fit.p_at_least(int(round(line + 0.5)))
        return None


@dataclass
class Alert:
    quote: Quote
    level: str
    fair_p: float
    ev: float
    refs: dict          # group -> fair p from that group
    ref_prices: dict    # group -> the raw odds that group offers at this exact line/side

    @property
    def fair_odds(self) -> float:
        return 1.0 / self.fair_p

    def key(self) -> str:
        q = self.quote
        return "|".join(str(x) for x in (*q.selection_key(), q.source))


def build_views(quotes: list[Quote], th: Thresholds) -> dict:
    """market_key -> group -> SourceView"""
    views: dict = defaultdict(dict)
    grouped: dict = defaultdict(list)
    for q in quotes:
        grouped[(q.market_key(), q.group)].append(q)
    for (mkey, group), qs in grouped.items():
        v = SourceView(group=group)
        by_line: dict = defaultdict(dict)
        for q in qs:
            v.sources.add(q.source)
            prev = v.prices.get((q.line, q.side))
            v.prices[(q.line, q.side)] = max(prev or 0, q.odds)
            by_line[q.line][q.side] = max(by_line[q.line].get(q.side, 0), q.odds)
        for line, sides in by_line.items():
            if OVER in sides and UNDER in sides:
                v.two_way[line] = devig_two_way(sides[OVER], sides[UNDER])
            elif OVER in sides:
                v.one_sided[line] = implied(sides[OVER])
        v.build(th)
        views[mkey][group] = v
    return views


def detect(quotes: list[Quote], th: Thresholds) -> list[Alert]:
    views = build_views(quotes, th)
    alerts: dict = {}
    for q in quotes:
        if q.odds > th.max_odds or q.odds <= 1.0:
            continue
        refs, ref_prices = {}, {}
        for group, v in views.get(q.market_key(), {}).items():
            if group == q.group:
                continue
            p = v.p_over(q.line, th)
            if p is None:
                continue
            refs[group] = p if q.side == OVER else 1.0 - p
            if (q.line, q.side) in v.prices:
                ref_prices[group] = v.prices[(q.line, q.side)]
        if not refs:
            continue
        # conservative: the price must be good against EVERY other bookmaker, so use the
        # reference least favourable to this bet (prop prices disagree a lot between books)
        fair_p = min(refs.values())
        if fair_p < th.min_prob:
            continue
        ev = expected_value(q.odds, fair_p)
        if ev >= th.error_ev:
            level = ERROR
        elif ev >= th.value_ev and (len(refs) >= 2 or ev >= th.value_ev_single):
            level = VALUE
        else:
            continue
        alert = Alert(q, level, fair_p, ev, refs, ref_prices)
        # keep one alert per selection+source (best odds)
        prev = alerts.get(alert.key())
        if prev is None or q.odds > prev.quote.odds:
            alerts[alert.key()] = alert
    return sorted(alerts.values(), key=lambda a: -a.ev)
