"""Does the model predict better than the pure streak? Checked on the stored matches.

Every past match is predicted using ONLY the matches played before it, for a range of
lines per market, then compared with what happened:

* log loss / Brier score: lower is better (both measure how good the probabilities are)
* calibration: when a method says 70 %, does it happen 70 % of the time?
* "streaks" subset: lines that were a streak (>= 60 % in the last 20) - what the channel bets
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field

from .model import ModelSet, ModelSettings, player_stat
from .models import (CARDS, CORNERS, FOULS_COMMITTED, FOULS_TOTAL, FOULS_WON, SAVES, SHOTS,
                     SHOTS_ON_TARGET, STAT_LABELS_ES)
from .streaks import StreakSettings, count, player_values, team_values

TEAM_LINES = {SHOTS: range(7, 19), SHOTS_ON_TARGET: range(2, 9), CORNERS: range(2, 9),
              CARDS: range(1, 6), FOULS_COMMITTED: range(8, 17), SAVES: range(1, 7)}
PLAYER_LINES = {SHOTS: range(1, 5), SHOTS_ON_TARGET: range(1, 4), FOULS_WON: range(1, 5),
                FOULS_COMMITTED: range(1, 4), FOULS_TOTAL: range(1, 6)}
BINS = [(0.0, 0.2), (0.2, 0.4), (0.4, 0.5), (0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.01)]


@dataclass
class Score:
    n: int = 0
    loss: float = 0.0
    brier: float = 0.0
    p_sum: float = 0.0
    y_sum: int = 0

    def add(self, p: float, y: int) -> None:
        p = min(max(p, 1e-4), 1 - 1e-4)
        self.n += 1
        self.loss += -math.log(p if y else 1 - p)
        self.brier += (p - y) ** 2
        self.p_sum += p
        self.y_sum += y

    @property
    def log_loss(self) -> float:
        return self.loss / self.n if self.n else float("nan")

    @property
    def mean_brier(self) -> float:
        return self.brier / self.n if self.n else float("nan")


@dataclass
class Report:
    matches: int = 0
    scores: dict = field(default_factory=lambda: defaultdict(Score))   # (kind, method) -> Score
    by_stat: dict = field(default_factory=lambda: defaultdict(Score))  # (kind, stat, method) -> Score
    calib: dict = field(default_factory=lambda: defaultdict(Score))    # (kind, method, bin) -> Score
    streaks: dict = field(default_factory=lambda: defaultdict(Score))  # (kind, method) -> Score
    rare: dict = field(default_factory=lambda: defaultdict(Score))     # same, events that rarely happened
    bins: dict = field(default_factory=lambda: defaultdict(dict))      # (period, kind, stat) -> {logit: [n, y]}
    leagues: dict = field(default_factory=lambda: defaultdict(int))    # league -> matches
    period: int = 0                                                    # 0 older half, 1 newer half

    def add(self, kind: str, stat: str, p_streak: float, p_model: float, y: int, is_streak: bool,
            is_rare: bool = False) -> None:
        pm = min(max(p_model, 1e-4), 1 - 1e-4)
        x = round(math.log(pm / (1 - pm)) * 20) / 20          # logit in steps of 0.05
        cell = self.bins[(self.period, kind, stat)].setdefault(x, [0, 0])
        cell[0] += 1
        cell[1] += y
        for method, p in (("racha", p_streak), ("modelo", p_model)):
            self.scores[(kind, method)].add(p, y)
            self.by_stat[(kind, stat, method)].add(p, y)
            b = next(i for i, (lo, hi) in enumerate(BINS) if lo <= p < hi)
            self.calib[(kind, method, b)].add(p, y)
            if is_streak:
                self.streaks[(kind, method)].add(p, y)
            if is_rare:
                self.rare[(kind, method)].add(p, y)


def run(snap, st: StreakSettings | None = None, ms: ModelSettings | None = None,
        warmup_days: float = 75.0, players: bool = True) -> Report:
    st = st or StreakSettings()
    ms = ms or ModelSettings(player_min_minutes=st.player_min_minutes)
    rep = Report()
    events = sorted(snap.matches.items(), key=lambda kv: kv[1]["ts"])
    if not events:
        return rep
    first_ts = events[0][1]["ts"]
    by_day: dict = defaultdict(list)
    for eid, m in events:
        if m["ts"] - first_ts >= warmup_days * 86400:
            by_day[m["ts"] // 86400].append((eid, m))
    days = sorted(by_day)
    split_day = days[len(days) // 2] if days else 0

    for day in days:
        todays = by_day[day]
        rep.period = int(day >= split_day)
        cutoff = day * 86400                           # only matches before this day
        models = ModelSet(snap, ms, as_of=cutoff)
        for eid, m in todays:
            league = m.get("league")
            tm = models.team_model(league if hasattr(snap, "team_league") else None)
            rep.leagues[league or "-"] += 1
            counted = False
            for team, opp, home in ((m["home_id"], m["away_id"], True), (m["away_id"], m["home_id"], False)):
                row = snap.team_match.get((eid, team))
                if not row:
                    continue
                for stat, lines in TEAM_LINES.items():
                    if row.get(stat) is None:
                        continue
                    values = team_values(snap, team, stat, st, before=cutoff)
                    if len(values) < st.min_games:
                        continue
                    for k in lines:
                        hits, _ = count(values, k)
                        p_streak = (hits + st.prior_hits) / (len(values) + st.prior_hits + st.prior_misses)
                        rep.add("equipos", stat, p_streak, tm.prob(stat, team, opp, home, k),
                                int(row[stat] >= k), hits / len(values) >= st.min_hit_rate,
                                hits / len(values) <= 0.2)
                        counted = True
            for prow in (snap.event_players.get(eid, []) if players else []):
                if prow["minutes"] < st.player_min_minutes:
                    continue          # bets on players assume he plays (you check the line-ups)
                team = prow["team_id"]
                home = team == m["home_id"]
                opp = m["away_id"] if home else m["home_id"]
                for stat, lines in PLAYER_LINES.items():
                    values = player_values(snap, prow["player_id"], stat, st, before=cutoff)
                    if len(values) < st.player_min_games:
                        continue
                    actual = player_stat(prow, stat)
                    for k in lines:
                        hits, _ = count(values, k)
                        p_streak = (hits + st.prior_hits) / (len(values) + st.prior_hits + st.prior_misses)
                        p_model = models.players.prob(stat, prow["player_id"], team, opp, home, k, tm)
                        rep.add("jugadores", stat, p_streak, p_model, int(actual >= k),
                                hits / len(values) >= st.min_hit_rate, hits / len(values) <= 0.2)
            rep.matches += counted
    return rep


def _pct(x: float) -> str:
    return f"{x:5.1%}" if x == x else "   - "


def format_report(rep: Report) -> str:
    out = [f"Comprobación con {rep.matches} partidos pasados "
           "(cada uno calculado solo con los partidos anteriores)", ""]
    for kind in ("equipos", "jugadores"):
        r, m = rep.scores.get((kind, "racha")), rep.scores.get((kind, "modelo"))
        if not r or not r.n:
            continue
        better = (r.log_loss - m.log_loss) / r.log_loss
        verdict = (f"el modelo acierta mejor, un {better:.1%}" if better > 0
                   else f"la racha acierta mejor, un {-better:.1%}")
        out.append(f"== {kind.upper()} ({r.n} líneas) ==")
        out.append(f"  log loss   racha {r.log_loss:.4f} | modelo {m.log_loss:.4f}   (menos es mejor: {verdict})")
        out.append(f"  Brier      racha {r.mean_brier:.4f} | modelo {m.mean_brier:.4f}")
        out.append("  Por mercado (log loss racha → modelo):")
        for stat in (TEAM_LINES if kind == "equipos" else PLAYER_LINES):
            a, b = rep.by_stat.get((kind, stat, "racha")), rep.by_stat.get((kind, stat, "modelo"))
            if a and a.n:
                out.append(f"    {STAT_LABELS_ES[stat]:<18} {a.log_loss:.4f} → {b.log_loss:.4f}  ({a.n} líneas)")
        out.append("  Calibración: cuando dice X %, ¿cuánto pasó de verdad?")
        out.append("    tramo       racha: dice / pasó (n)       modelo: dice / pasó (n)")
        for i, (lo, hi) in enumerate(BINS):
            cells = []
            for method in ("racha", "modelo"):
                s = rep.calib.get((kind, method, i))
                cells.append(f"{_pct(s.p_sum / s.n)} / {_pct(s.y_sum / s.n)} ({s.n:>5})" if s and s.n
                             else f"{'-':>23}")
            out.append(f"    {lo:.0%}-{min(hi, 1):.0%}".ljust(16) + f"{cells[0]:<29}{cells[1]}")
        sr, sm = rep.streaks.get((kind, "racha")), rep.streaks.get((kind, "modelo"))
        if sr and sr.n:
            out.append(f"  Solo rachas (≥60 % en sus últimos partidos, lo que apuesta el canal), {sr.n} líneas:")
            out.append(f"    pasó {sr.y_sum / sr.n:.1%} · racha decía {sr.p_sum / sr.n:.1%} · "
                       f"modelo decía {sm.p_sum / sm.n:.1%}")
        rr, rm = rep.rare.get((kind, "racha")), rep.rare.get((kind, "modelo"))
        if rr and rr.n:
            out.append(f"  Sucesos raros (≤20 % en sus últimos partidos, donde salen las cuotas largas), {rr.n} líneas:")
            out.append(f"    pasó {rr.y_sum / rr.n:.1%} · racha decía {rr.p_sum / rr.n:.1%} · "
                       f"modelo decía {rm.p_sum / rm.n:.1%}")
        out.append("")
    return "\n".join(out)


def tune(snap, st: StreakSettings, base: ModelSettings) -> str:
    """Team log loss for a few half-lives and prior strengths (lower is better)."""
    out = ["Ajuste del modelo (equipos, log loss: menos es mejor)",
           "  media vida (días) × partidos de contracción"]
    results = []
    for half_life in (60, 100, 150, 250, 400):
        for prior in (2, 5, 10):
            ms = ModelSettings(half_life_days=half_life, prior_matches=prior, max_age_days=base.max_age_days,
                               player_prior_matches=base.player_prior_matches,
                               player_min_minutes=base.player_min_minutes)
            rep = run(snap, st, ms, players=False)
            ll = rep.scores[("equipos", "modelo")].log_loss
            results.append((ll, half_life, prior))
            out.append(f"  {half_life:>4} días · {prior:>2} partidos → {ll:.4f}")
    racha = rep.scores[("equipos", "racha")].log_loss
    ll, half_life, prior = min(results)
    out.append(f"  racha pura → {racha:.4f}")
    out.append(f"Mejor: half_life_days: {half_life}, prior_matches: {prior} "
               f"(ponlo en config.yaml, apartado streaks → model)")
    return "\n".join(out)


def calibrate(snap, st: StreakSettings, ms: ModelSettings):
    """Backtest, fit the recalibration and describe it. Returns (Calibration, text)."""
    from .calibration import Calibration, _sigmoid
    rep = run(snap, st, ms)
    cal = Calibration.fit(rep)
    out = [f"Recalibración con {rep.matches} partidos "
           f"({', '.join(f'{k} {v}' for k, v in sorted(rep.leagues.items()))})",
           "Ajustada con la mitad antigua y comprobada con la mitad reciente (log loss: menos es mejor):"]
    out += [f"  {n}" for n in cal.notes]
    for kind in ("equipos", "jugadores"):
        cells: dict = defaultdict(lambda: [0, 0.0, 0.0, 0.0])      # bin -> [n, sum p raw, sum p cal, hits]
        for (period, k, stat), bins in rep.bins.items():
            if period != 1 or k != kind:
                continue
            for x, (n, y) in bins.items():
                p_raw = _sigmoid(x)
                p_cal = cal.apply(kind, stat, p_raw)
                b = next(i for i, (lo, hi) in enumerate(BINS) if lo <= p_cal < hi)
                c = cells[b]
                c[0] += n
                c[1] += p_raw * n
                c[2] += p_cal * n
                c[3] += y
        if not cells:
            continue
        out.append(f"  {kind.upper()} tras recalibrar (mitad reciente): dice / pasó (n)")
        for i, (lo, hi) in enumerate(BINS):
            n, _, pc, y = cells.get(i, [0, 0, 0, 0])
            if n:
                out.append(f"    {lo:.0%}-{min(hi, 1):.0%}".ljust(16) + f"{pc / n:5.1%} / {y / n:5.1%} ({n:>6})")
    return cal, "\n".join(out)
