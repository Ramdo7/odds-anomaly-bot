"""Replay finished matches with the prices that were really on offer (odds archive), league by league.

For every archived match whose result is already in the ESPN history:
  1. take the bookmakers' prices as they were at a moment (default: 3 hours before kick-off),
  2. compute the picks exactly as the bot does, with that league's rules and using only matches
     played BEFORE that one (streaks and model; the daily recalibration is the current one),
  3. settle them with the real result: stake x (odds - 1) if won, - stake if lost, 0 if void.

compare() replays each league with other rules, so every league can have its own strategy.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from .history import find_match
from .model import ModelSet, ModelSettings
from .notify import LEAGUE_TAGS, MADRID, bet_text, eur, odds
from .streaks import LEAGUE_NAMES, OUTLIER, StreakPick, as_rules, evaluate, is_alert
from .tracking import actual_count

MIN_BETS = 100     # below this, a league's result depends mostly on luck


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


def run(archive, snap, st, ms: ModelSettings, calibration=None, moment: str | float = 3,
        models_by_day: dict | None = None, league: str | None = None) -> tuple[list[SimPick], int]:
    """Returns (settled picks, matches replayed). st: StreakSettings or Rules (per league).
    models_by_day: cache shared between runs. league: only that league (ESPN code)."""
    rules = as_rules(st)
    team_league = getattr(snap, "team_league", None) or {}
    out: list[SimPick] = []
    models_by_day = {} if models_by_day is None else models_by_day
    replayed = 0
    for home_id, away_id, day, kickoff in archive.matches():
        if league is not None and (team_league.get(home_id) or "esp.1") != league:
            continue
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
        for pk in evaluate(overs, unders, info, snap, rules, models_by_day[day], before=kickoff):
            actual = actual_count(snap, eid, pk.scope, pk.subject_id, pk.stat)
            result = -1 if actual is None else int(actual >= pk.threshold)
            out.append(SimPick(pk, actual, result))
    return out, replayed


def _played(picks):
    return [p for p in picks if p.result in (0, 1)]


def _summary(picks: list[SimPick]) -> str:
    played = _played(picks)
    won = sum(p.result for p in played)
    staked = sum(p.pick.stake for p in played)
    return (f"{len(played)} apuestas · {won} ✅ {len(played) - won} ❌ · apostado {eur(staked)} · "
            f"<b>{eur(sum(p.profit for p in played), sign=True)}</b>")


def _when(moment) -> str:
    return {"primera": "la primera cuota vista", "cierre": "la última cuota antes del partido"}.get(
        str(moment), f"las cuotas de {moment} h antes del partido")


def format_report(picks: list[SimPick], replayed: int, st, moment, show_picks: bool = True) -> str:
    rules = as_rules(st)
    out = [f"🧪 <b>Simulación</b> con {replayed} partidos ya jugados, usando {_when(moment)}"]
    if not picks:
        out.append("Ningún pick con estas reglas (o aún no hay partidos jugados en el archivo de cuotas).")
        return "\n".join(out)
    by_league: dict = defaultdict(list)
    for p in picks:
        by_league[p.pick.league or "esp.1"].append(p)
    for league, items in sorted(by_league.items(), key=lambda kv: LEAGUE_NAMES.get(kv[0], kv[0])):
        model = [p for p in items if p.pick.method != OUTLIER]
        outlier = [p for p in items if p.pick.method == OUTLIER]
        alerts = [p for p in items if is_alert(p.pick, rules)]
        few = " ⚠️ pocos datos" if len(_played(items)) < MIN_BETS else ""
        out += ["", f"<b>{LEAGUE_TAGS.get(league, league)}</b>: {_summary(items)}{few}",
                f"  🎯 modelo: {_summary(model)}" if model else "  🎯 modelo: ninguno",
                f"  ⚠️ fuera de mercado: {_summary(outlier)}" if outlier else "  ⚠️ fuera de mercado: ninguno",
                f"  Solo los avisos: {_summary(alerts)}" if alerts else "  Solo los avisos: ninguno"]
        by_day: dict = defaultdict(list)
        for p in items:
            by_day[p.pick.local_date()].append(p)
        out += [f"  {day:%d/%m}  {_summary(d)}" for day, d in sorted(by_day.items())]
    out += ["", f"<b>Total</b>: {_summary(picks)}"]
    if show_picks:
        out += ["", "<b>Picks</b>"]
        for p in sorted(picks, key=lambda x: x.pick.start):
            mark = {1: "✅", 0: "❌"}.get(p.result, "➖")
            did = f"hizo {p.actual}" if p.actual is not None else "no jugó"
            out.append(f"{mark} {p.pick.local_date():%d/%m} {LEAGUE_NAMES.get(p.pick.league, '')} · "
                       f"{bet_text(p.pick)} ({did}) · {eur(p.pick.stake)} a {odds(p.pick.best_odds)} en "
                       f"{p.pick.best_source} · justa {odds(p.pick.est_odds)} · "
                       f"{eur(p.profit, sign=True) if p.result in (0, 1) else 'anulada'}")
    out += ["", f"ℹ️ Con menos de {MIN_BETS} apuestas en una liga, su resultado depende sobre todo de la suerte."]
    return "\n".join(out)


VARIANTS = {
    "min_hit_rate": [0.55, 0.60, 0.70],
    "list_min_ev": [0.10, 0.20],
    "max_est_odds": [1.60, 2.00],
}


def compare(archive, snap, st, ms: ModelSettings, calibration=None, moment: str | float = 3, top: int = 5) -> str:
    """Each league replayed with 12 combinations of rules (same matches, same prices)."""
    rules = as_rules(st)
    team_league = getattr(snap, "team_league", None) or {}
    leagues = sorted({team_league.get(h) or "esp.1" for h, _, _, _ in archive.matches()},
                     key=lambda c: LEAGUE_NAMES.get(c, c))
    cache: dict = {}
    out = [f"🧪 <b>Comparación de reglas por liga</b> ({_when(moment)})",
           "racha · EV mín. · cuota justa máx. → apuestas · aciertos · resultado"]
    suggestions = []
    for league in leagues:
        current = rules.get(league)
        rows = []
        for rate in VARIANTS["min_hit_rate"]:
            for ev in VARIANTS["list_min_ev"]:
                for fair in VARIANTS["max_est_odds"]:
                    variant = rules.with_league(league, min_hit_rate=rate, list_min_ev=ev, max_est_odds=fair)
                    picks, replayed = run(archive, snap, variant, ms, calibration, moment, cache, league)
                    played = _played(picks)
                    rows.append((sum(p.profit for p in played), len(played), sum(p.result for p in played),
                                 rate, ev, fair))
        if not replayed:
            continue
        rows.sort(reverse=True)
        out += ["", f"<b>{LEAGUE_TAGS.get(league, league)}</b> ({replayed} partidos)"]
        now_key = (current.min_hit_rate, current.list_min_ev, current.max_est_odds)
        shown = rows[:top] + [r for r in rows[top:] if (r[3], r[4], r[5]) == now_key]
        for profit, n, won, rate, ev, fair in shown:
            tag = " ← ahora" if (rate, ev, fair) == now_key else ""
            out.append(f"{round(rate * 20)}/20 · {ev:+.0%} · {odds(fair)} → {n} · {won} · "
                       f"<b>{eur(profit, sign=True)}</b>{tag}")
        best = rows[0]
        if best[1] < MIN_BETS:
            out.append(f"⚠️ Pocos datos ({best[1]} apuestas): mejor no cambiar todavía las reglas de esta liga.")
        elif (best[3], best[4], best[5]) != now_key:
            suggestions.append((league, best))
    if suggestions:
        out += ["", "<b>Con datos suficientes, estas ligas ganarían más con otras reglas.</b> "
                    "Para aplicarlas, añade en config.yaml, dentro de la liga:"]
        for league, (_, _, _, rate, ev, fair) in suggestions:
            out.append(f"{LEAGUE_NAMES.get(league, league)} →   rules: {{min_hit_rate: {rate}, "
                       f"list_min_ev: {ev}, max_est_odds: {fair}}}")
    return "\n".join(out)
