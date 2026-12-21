"""Replay finished matches with the prices that were really on offer (odds archive).

For every archived match whose result is already in the ESPN history:
  1. take the bookmakers' prices as they were at a moment (default: 3 hours before kick-off),
  2. compute the picks exactly as the bot does, using only matches played BEFORE that one
     (streaks and model; the daily recalibration is the current one),
  3. settle them with the real result: stake x (odds - 1) if won, - stake if lost, 0 if void.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime

from .history import find_match
from .model import ModelSet, ModelSettings
from .notify import MADRID, bet_text, eur, odds
from .streaks import OUTLIER, StreakPick, StreakSettings, evaluate, is_alert
from .tracking import actual_count


@dataclass
class SimPick:
    pick: StreakPick
    actual: int | None
    result: int          # 1 won, 0 lost, -1 void

    @property
    def profit(self) -> float:
        if self.result == 1:
            return self.pick.stake * (self.pick.best_odds - 1)
        if self.result == 0:
            return -self.pick.stake
        return 0.0


def run(archive, snap, st: StreakSettings, ms: ModelSettings, calibration=None,
        moment: str | float = 3, models_by_day: dict | None = None) -> tuple[list[SimPick], int]:
    """Returns (settled picks, matches replayed). models_by_day: cache shared between runs."""
    out: list[SimPick] = []
    models_by_day = {} if models_by_day is None else models_by_day
    replayed = 0
    for home_id, away_id, day, kickoff in archive.matches():
        eid = find_match(snap, home_id, away_id, kickoff)
        if eid is None:
            continue                       # not played yet (or not in the history)
        overs, unders, info = archive.lines_at(home_id, away_id, day, moment)
        if not overs:
            continue
        replayed += 1
        if day not in models_by_day:       # the model as it was that morning
            start_of_day = datetime(day.year, day.month, day.day, tzinfo=MADRID).timestamp()
            models_by_day[day] = ModelSet(snap, ms, calibration, as_of=start_of_day)
        for pk in evaluate(overs, unders, info, snap, st, models_by_day[day], before=kickoff):
            actual = actual_count(snap, eid, pk.scope, pk.subject_id, pk.stat)
            result = -1 if actual is None else int(actual >= pk.threshold)
            out.append(SimPick(pk, actual, result))
    return out, replayed


def _summary(picks: list[SimPick]) -> str:
    played = [p for p in picks if p.result in (0, 1)]
    won = sum(p.result for p in played)
    staked = sum(p.pick.stake for p in played)
    return (f"{len(played)} apuestas · {won} ✅ {len(played) - won} ❌ · apostado {eur(staked)} · "
            f"resultado <b>{eur(sum(p.profit for p in played), sign=True)}</b>")


def format_report(picks: list[SimPick], replayed: int, st: StreakSettings, moment, show_picks: bool = True) -> str:
    when = {"primera": "la primera cuota vista", "cierre": "la última cuota antes del partido"}.get(
        str(moment), f"las cuotas de {moment} h antes del partido")
    out = [f"🧪 <b>Simulación</b> con {replayed} partidos ya jugados, usando {when}"]
    if not picks:
        out.append("Ningún pick con estas reglas (o aún no hay partidos jugados en el archivo de cuotas).")
        return "\n".join(out)
    by_day: dict = defaultdict(list)
    for p in picks:
        by_day[p.pick.local_date()].append(p)
    out.append("")
    for day, items in sorted(by_day.items()):
        out.append(f"{day:%d/%m}  {_summary(items)}")
    model = [p for p in picks if p.pick.method != OUTLIER]
    outlier = [p for p in picks if p.pick.method == OUTLIER]
    alerts = [p for p in picks if is_alert(p.pick, st)]
    out += ["", f"<b>Total</b>: {_summary(picks)}",
            f"  🎯 picks del modelo: {_summary(model)}" if model else "  🎯 picks del modelo: ninguno",
            f"  ⚠️ fuera de mercado: {_summary(outlier)}" if outlier else "  ⚠️ fuera de mercado: ninguno",
            f"  Solo los avisos (EV ≥ {st.alert_min_ev:+.0%}): {_summary(alerts)}" if alerts
            else "  Solo los avisos: ninguno"]
    if show_picks:
        out += ["", "<b>Picks</b>"]
        for p in sorted(picks, key=lambda x: x.pick.start):
            mark = {1: "✅", 0: "❌"}.get(p.result, "➖")
            did = f"hizo {p.actual}" if p.actual is not None else "no jugó"
            out.append(f"{mark} {p.pick.local_date():%d/%m} {bet_text(p.pick)} ({did}) · {eur(p.pick.stake)} a "
                       f"{odds(p.pick.best_odds)} en {p.pick.best_source} · justa {odds(p.pick.est_odds)} · "
                       f"{eur(p.profit, sign=True) if p.result in (0, 1) else 'anulada'}")
    out += ["", "ℹ️ Con pocas decenas de apuestas el resultado depende mucho de la suerte."]
    return "\n".join(out)


VARIANTS = {
    "min_hit_rate": [0.55, 0.60, 0.70],
    "list_min_ev": [0.10, 0.20],
    "max_est_odds": [1.60, 2.00],
}


def compare(archive, snap, st: StreakSettings, ms: ModelSettings, calibration=None, moment: str | float = 3) -> str:
    """The same replay with other rules, to see which would have earned more."""
    rows = []
    cache: dict = {}
    for rate in VARIANTS["min_hit_rate"]:
        for ev in VARIANTS["list_min_ev"]:
            for fair in VARIANTS["max_est_odds"]:
                variant = replace(st, min_hit_rate=rate, list_min_ev=ev, max_est_odds=fair)
                picks, _ = run(archive, snap, variant, ms, calibration, moment, cache)
                played = [p for p in picks if p.result in (0, 1)]
                rows.append((sum(p.profit for p in played), len(played), sum(p.result for p in played),
                             rate, ev, fair))
    out = ["🧪 <b>Comparación de reglas</b> (mismos partidos, mismas cuotas)",
           "racha · EV mín. · cuota justa máx. → apuestas · aciertos · resultado"]
    for profit, n, won, rate, ev, fair in sorted(rows, reverse=True):
        current = " ← ahora" if (rate, ev, fair) == (st.min_hit_rate, st.list_min_ev, st.max_est_odds) else ""
        out.append(f"{round(rate * 20)}/20 · {ev:+.0%} · {odds(fair)} → {n} · {won} · "
                   f"<b>{eur(profit, sign=True)}</b>{current}")
    return "\n".join(out)
