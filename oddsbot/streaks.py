"""Streak picks: how often an event happened in the last N matches vs the odds on offer.

Estimate (same idea the channel uses): smoothed hit rate
    p = (hits + prior_hits) / (n + prior_hits + prior_misses)      e.g. 17/20 -> 19/24 -> 1.26
Players only count matches where they played at least `player_min_minutes`.
Only "over" selections are considered ("10+ shots", "more than 4.5 corners").
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from .history import Snapshot
from .models import (CARDS, CORNERS, FOULS_COMMITTED, FOULS_WON, OVER, PLAYER, SAVES, SHOTS,
                     SHOTS_ON_TARGET, TEAM, Quote)
from .names import same_player, team_similarity

MADRID = ZoneInfo("Europe/Madrid")
TEAM_STATS = {SHOTS, SHOTS_ON_TARGET, CORNERS, CARDS, FOULS_COMMITTED, SAVES}
PLAYER_STATS = {SHOTS, SHOTS_ON_TARGET, FOULS_WON, FOULS_COMMITTED, SAVES}   # ESPN has no player tackles


@dataclass
class StreakSettings:
    window: int = 20
    min_games: int = 10
    min_hit_rate: float = 0.60     # only real streaks: event happened in >= 60 % of the matches
    player_min_minutes: int = 60
    prior_hits: float = 2.0
    prior_misses: float = 2.0
    min_odds: float = 1.18
    max_odds: float = 15.0
    list_min_ev: float = 0.10      # shown by the /rachas command
    alert_min_ev: float = 0.70     # pushed automatically
    min_team_match: float = 75.0

    @classmethod
    def from_cfg(cls, cfg: dict) -> "StreakSettings":
        s = cfg.get("streaks") or {}
        return cls(**{k: v for k, v in s.items() if k in cls.__dataclass_fields__})


@dataclass
class StreakPick:
    event_key: str
    home: str
    away: str
    start: datetime
    scope: str
    subject: str            # team or player name, as displayed
    stat: str
    line: float
    hits: int
    n: int
    run: int                # current consecutive hits (most recent matches)
    p: float
    best_odds: float
    best_source: str
    other_odds: dict = field(default_factory=dict)   # source -> odds

    @property
    def threshold(self) -> int:
        return int(round(self.line + 0.5))

    @property
    def est_odds(self) -> float:
        return 1.0 / self.p

    @property
    def ev(self) -> float:
        return self.best_odds * self.p - 1.0

    def key(self) -> str:
        return f"{self.event_key}|{self.scope}|{self.subject}|{self.stat}|{self.line}"

    def local_date(self):
        return self.start.astimezone(MADRID).date()


def count(values: list[int], threshold: int) -> tuple[int, int]:
    """(hits, current consecutive run) for values ordered newest first."""
    hits = sum(v >= threshold for v in values)
    run = 0
    for v in values:
        if v < threshold:
            break
        run += 1
    return hits, run


class _Resolver:
    """Map bookmaker team / player names to SofaScore ids."""

    def __init__(self, snap: Snapshot, st: StreakSettings):
        self.snap, self.st = snap, st
        self._team_cache: dict = {}
        self._player_cache: dict = {}

    def team(self, name: str):
        if name not in self._team_cache:
            best, score = None, 0.0
            for tid, tname in self.snap.team_names.items():
                s = team_similarity(name, tname)
                if s > score:
                    best, score = tid, s
            self._team_cache[name] = best if score >= self.st.min_team_match else None
        return self._team_cache[name]

    def player(self, name: str, team_ids: tuple):
        key = (name, team_ids)
        if key not in self._player_cache:
            cands = {pid for t in team_ids if t for pid in self.snap.team_players.get(t, ())}
            hits = [pid for pid in cands if same_player(name, self.snap.player_names[pid])]
            self._player_cache[key] = hits[0] if len(hits) == 1 else None
        return self._player_cache[key]


def compute(quotes: list[Quote], snap: Snapshot, st: StreakSettings, now: datetime) -> list[StreakPick]:
    res = _Resolver(snap, st)

    # group every bookmaker's price under the SofaScore id of the team / player, so that
    # "Oyarzabal, Mikel" (bwin) and "M. Oyarzabal" (Winamax) are one single event
    offers: dict = defaultdict(dict)
    sample: dict = {}
    for q in quotes:
        if q.side != OVER or q.event.start <= now:
            continue
        if not ((q.scope == TEAM and q.stat in TEAM_STATS) or (q.scope == PLAYER and q.stat in PLAYER_STATS)):
            continue
        home_id, away_id = res.team(q.event.home), res.team(q.event.away)
        if q.scope == TEAM:
            sid = home_id if q.subject == "home" else away_id
        else:
            sid = res.player(q.subject, (home_id, away_id))
        if not sid:
            continue
        gk = (q.event.key, q.scope, sid, q.stat, q.line)
        offers[gk][q.source] = max(offers[gk].get(q.source, 0), q.odds)
        sample.setdefault(gk, q)

    picks = []
    for gk, by_source in offers.items():
        q = sample[gk]
        ev, sid = q.event, gk[2]
        if q.scope == TEAM:
            values = [r[q.stat] for r in snap.team_series.get(sid, []) if r.get(q.stat) is not None][:st.window]
            display = ev.home if q.subject == "home" else ev.away
        else:
            rows = [r for r in snap.player_rows.get(sid, []) if r["minutes"] >= st.player_min_minutes]
            if q.stat == SAVES:
                # goalkeeper: his team's saves in the matches he played
                team_rows = (snap.team_match.get((r["event_id"], r["team_id"])) for r in rows)
                values = [t[SAVES] for t in team_rows if t and t.get(SAVES) is not None][:st.window]
            else:
                values = [r[q.stat] for r in rows if r.get(q.stat) is not None][:st.window]
            display = snap.player_names.get(sid, q.subject)

        n = len(values)
        if n < st.min_games:
            continue
        hits, run = count(values, q.threshold)
        if hits / n < st.min_hit_rate:
            continue            # not a streak; smoothing would also inflate rare events
        p = (hits + st.prior_hits) / (n + st.prior_hits + st.prior_misses)
        best_source = max(by_source, key=by_source.get)
        best = by_source[best_source]
        if not (st.min_odds <= best <= st.max_odds):
            continue
        picks.append(StreakPick(
            event_key=ev.key, home=ev.home, away=ev.away, start=ev.start, scope=q.scope,
            subject=display, stat=q.stat, line=q.line, hits=hits, n=n, run=run, p=p,
            best_odds=best, best_source=best_source,
            other_odds={s: o for s, o in by_source.items() if s != best_source}))
    return sorted(picks, key=lambda x: -x.ev)


def todays(picks: list[StreakPick], day, min_ev: float) -> list[StreakPick]:
    return [p for p in picks if p.local_date() == day and p.ev >= min_ev]
