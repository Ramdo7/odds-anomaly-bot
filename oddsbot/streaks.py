"""Picks: estimated probability of each "over" market vs the best odds on offer.

How the probability is estimated (streaks.method in config.yaml):

* model  (default) — situational model, see model.py: venue, opponent, recent form, one set of
  team ratings per league; then recalibrated with its own backtest (calibration.py) and,
  optionally, mixed with what the other bookmakers think (market_weight)
* streak — the channel's way: smoothed hit rate p = (hits + 2) / (n + 4)

The streak (hits in the last 20 matches) is always computed and shown; with
require_streak: true only real streaks (>= min_hit_rate) are listed.
Players only count matches where they played at least `player_min_minutes`.
"""
from __future__ import annotations

import math
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from .history import Snapshot
from .model import ModelSet, ModelSettings, player_stat
from .models import (CARDS, CORNERS, FOULS_COMMITTED, FOULS_TOTAL, FOULS_WON, OVER, PLAYER, SAVES, SHOTS,
                     SHOTS_ON_TARGET, TEAM, UNDER, Quote)
from .names import same_player, team_similarity

MADRID = ZoneInfo("Europe/Madrid")
TEAM_STATS = {SHOTS, SHOTS_ON_TARGET, CORNERS, CARDS, FOULS_COMMITTED, SAVES}
PLAYER_STATS = {SHOTS, SHOTS_ON_TARGET, FOULS_WON, FOULS_COMMITTED, FOULS_TOTAL, SAVES}  # no player tackles


@dataclass
class StreakSettings:
    method: str = "model"          # "model" or "streak"
    window: int = 20
    min_games: int = 10            # teams
    player_min_games: int = 14     # players: matches of 60+ minutes in the window
    require_streak: bool = False   # True: only list events that happened in >= min_hit_rate of the window
    min_hit_rate: float = 0.60
    best_line_only: bool = True    # one line per team/player and market (the best EV)
    player_min_minutes: int = 60
    prior_hits: float = 2.0
    prior_misses: float = 2.0
    min_odds: float = 1.18
    max_odds: float = 8.0
    min_prob: float = 0.03
    max_est_odds: float = 100.0    # only picks whose estimated odds are at most this
    max_prob: float = 0.97
    list_min_ev: float = 0.10      # shown by the /rachas command
    alert_min_ev: float = 0.70     # pushed automatically
    alert_max_odds: float = 15.0   # ... only up to these odds
    alert_max_est_odds: float = 100.0  # ... and estimated odds up to this
    min_team_match: float = 75.0
    market_weight: float = 0.0     # 0 = model only; 0.4 = 60 % model + 40 % other bookmakers (logit scale)
    market_margin: float = 1.08    # margin assumed on over-only prices when removing it
    calibrate: bool = True         # apply data/calibration.json when it exists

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
    p: float                # final probability (model, calibrated, mixed with the market)
    best_odds: float
    best_source: str
    other_odds: dict = field(default_factory=dict)   # source -> odds
    p_streak: float | None = None
    p_model: float | None = None                     # model only (calibrated)
    p_market: float | None = None                    # other bookmakers, margin removed
    expected: float | None = None                    # model's expected count
    home_id: int | None = None
    away_id: int | None = None
    subject_id: int | None = None
    team_id: int | None = None
    league: str | None = None                        # ESPN league code
    method: str = "streak"
    lineup: bool | None = None                       # players: True starter, False bench, None unknown

    @property
    def threshold(self) -> int:
        return int(round(self.line + 0.5))

    @property
    def est_odds(self) -> float:
        return 1.0 / self.p

    @property
    def ev(self) -> float:
        return self.best_odds * self.p - 1.0

    @property
    def match_id(self) -> str:
        if self.home_id and self.away_id:
            return f"{self.home_id}-{self.away_id}-{self.local_date():%Y%m%d}"
        return self.event_key

    def market_key(self) -> str:
        """Team/player + market, without the line."""
        return f"{self.match_id}|{self.scope}|{self.subject_id or self.subject}|{self.stat}"

    def key(self) -> str:
        return f"{self.market_key()}|{self.line}"

    def local_date(self):
        return self.start.astimezone(MADRID).date()


class PickList(list):
    """compute()'s picks, plus the best current price of every line (for closing-line value)."""
    prices: dict


def count(values: list[int], threshold: int) -> tuple[int, int]:
    """(hits, current consecutive run) for values ordered newest first."""
    hits = sum(v >= threshold for v in values)
    run = 0
    for v in values:
        if v < threshold:
            break
        run += 1
    return hits, run


def _logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def blend(p_model: float, p_market: float | None, weight: float) -> float:
    """Mix in logit scale: weight 0 -> model only, 1 -> market only."""
    if p_market is None or weight <= 0:
        return p_model
    x = (1 - weight) * _logit(p_model) + weight * _logit(p_market)
    return 1 / (1 + math.exp(-x))


class Resolver:
    """Map bookmaker team / player names to ESPN ids (within the match's league when known)."""

    def __init__(self, snap: Snapshot, st: StreakSettings, league_codes: dict | None = None):
        self.snap, self.st = snap, st
        self.league_codes = league_codes or {}          # bookmaker league name -> ESPN code
        self._team_cache: dict = {}
        self._player_cache: dict = {}

    def team(self, name: str, league_name: str = ""):
        code = self.league_codes.get(league_name)
        key = (name, code)
        if key not in self._team_cache:
            team_league = getattr(self.snap, "team_league", {}) or {}
            candidates = [t for t in self.snap.team_names if team_league.get(t) == code] if code else []
            best, score = None, 0.0
            for tid in candidates or self.snap.team_names:
                s = team_similarity(name, self.snap.team_names[tid])
                if s > score:
                    best, score = tid, s
            self._team_cache[key] = best if score >= self.st.min_team_match else None
        return self._team_cache[key]

    def player(self, name: str, team_ids: tuple):
        """(player id, his team id) or (None, None)."""
        key = (name, team_ids)
        if key not in self._player_cache:
            hits = [(pid, t) for t in team_ids if t for pid in self.snap.team_players.get(t, ())
                    if same_player(name, self.snap.player_names[pid])]
            pids = {pid for pid, _ in hits}
            if len(pids) == 1:
                pid = hits[0][0]
                # the team he played for most recently, if he appears in both (transfer)
                rows = self.snap.player_rows.get(pid) or []
                recent = next((r.get("team_id") for r in rows if r.get("team_id") in team_ids), hits[0][1])
                self._player_cache[key] = (pid, recent)
            else:
                self._player_cache[key] = (None, None)
        return self._player_cache[key]

    def locate(self, q: Quote):
        """(home_id, away_id, subject id, subject's team id) of a quote, or None."""
        home_id, away_id = self.team(q.event.home, q.event.league), self.team(q.event.away, q.event.league)
        if not home_id or not away_id or home_id == away_id:
            return None
        if q.scope == TEAM:
            sid = home_id if q.subject == "home" else away_id
            return home_id, away_id, sid, sid
        sid, team_id = self.player(q.subject, (home_id, away_id))
        return (home_id, away_id, sid, team_id) if sid else None


def player_values(snap, pid, stat, st: StreakSettings, before: float | None = None) -> list[int]:
    """His counts in 60+ minute matches, newest first (team saves for goalkeepers)."""
    rows = [r for r in snap.player_rows.get(pid, []) if r["minutes"] >= st.player_min_minutes
            and (before is None or r["ts"] < before)]
    if stat == SAVES:
        team_rows = (snap.team_match.get((r["event_id"], r["team_id"])) for r in rows)
        return [t[SAVES] for t in team_rows if t and t.get(SAVES) is not None][:st.window]
    if stat == FOULS_TOTAL:
        return [player_stat(r, stat) for r in rows if r.get(FOULS_COMMITTED) is not None][:st.window]
    return [r[stat] for r in rows if r.get(stat) is not None][:st.window]


def team_values(snap, tid, stat, st: StreakSettings, before: float | None = None) -> list[int]:
    return [r[stat] for r in snap.team_series.get(tid, [])
            if r.get(stat) is not None and (before is None or r["ts"] < before)][:st.window]


def _fair(over: float, under: float | None, margin: float) -> float:
    """A bookmaker's own probability for an over, its margin removed."""
    if under:
        return (1 / over) / (1 / over + 1 / under)
    return min((1 / over) / margin, 0.99)


def compute(quotes: list[Quote], snap: Snapshot, st: StreakSettings, now: datetime,
            ms: ModelSettings | None = None, models: ModelSet | None = None,
            league_codes: dict | None = None) -> PickList:
    res = Resolver(snap, st, league_codes)
    use_model = st.method == "model"
    if use_model and models is None:
        models = ModelSet(snap, ms or ModelSettings(player_min_minutes=st.player_min_minutes))

    # group every bookmaker's price under the ESPN ids of the match and of the team / player,
    # so that "Oyarzabal, Mikel" (bwin) and "M. Oyarzabal" (Winamax) are one single event and
    # "Athletic Bilbao" / "Athletic Club" are one single match
    offers: dict = defaultdict(dict)
    unders: dict = defaultdict(dict)
    sample: dict = {}
    for q in quotes:
        if q.event.start <= now:
            continue
        if not ((q.scope == TEAM and q.stat in TEAM_STATS) or (q.scope == PLAYER and q.stat in PLAYER_STATS)):
            continue
        loc = res.locate(q)
        if not loc:
            continue
        home_id, away_id, sid, team_id = loc
        day = q.event.start.astimezone(MADRID).date()
        gk = (home_id, away_id, day, q.scope, sid, q.stat, q.line)
        book = unders if q.side == UNDER else offers
        book[gk][q.source] = max(book[gk].get(q.source, 0), q.odds)
        if q.side == OVER:
            sample.setdefault(gk, (q, team_id))

    picks = PickList()
    picks.prices = {f"{h}-{a}-{d:%Y%m%d}|{sc}|{sid}|{stt}|{ln}": max(by.values())
                    for (h, a, d, sc, sid, stt, ln), by in offers.items()}
    for gk, by_source in offers.items():
        home_id, away_id, _, scope, sid, stat, line = gk
        q, team_id = sample[gk]
        is_home = team_id == home_id
        opp = away_id if is_home else home_id
        if scope == TEAM:
            values = team_values(snap, sid, stat, st)
            display = snap.team_names.get(sid, q.event.home if q.subject == "home" else q.event.away)
            min_games = st.min_games
        else:
            values = player_values(snap, sid, stat, st)
            display = snap.player_names.get(sid, q.subject)
            min_games = st.player_min_games

        n = len(values)
        if n < min_games:
            continue
        threshold = int(round(line + 0.5))
        hits, run = count(values, threshold)
        if st.require_streak and hits / n < st.min_hit_rate:
            continue
        p_streak = (hits + st.prior_hits) / (n + st.prior_hits + st.prior_misses)
        best_source = max(by_source, key=by_source.get)
        best = by_source[best_source]
        p_model = expected = p_market = None
        if use_model:
            expected = models.expected(scope, stat, sid, team_id, opp, is_home)
            p_model = models.prob(scope, stat, sid, team_id, opp, is_home, threshold)
            others = [_fair(o, unders[gk].get(s), st.market_margin) for s, o in by_source.items()
                      if s != best_source]
            p_market = statistics.median(others) if others else None
            p = blend(p_model, p_market, st.market_weight)
        else:
            p = p_streak
            if hits / n < st.min_hit_rate:
                continue            # streak method: smoothing would inflate rare events
        if not (st.min_prob <= p <= st.max_prob) or 1.0 / p > st.max_est_odds:
            continue
        if not (st.min_odds <= best <= st.max_odds):
            continue
        picks.append(StreakPick(
            event_key=q.event.key, home=snap.team_names.get(home_id, q.event.home),
            away=snap.team_names.get(away_id, q.event.away), start=q.event.start, scope=scope,
            subject=display, stat=stat, line=line, hits=hits, n=n, run=run, p=p,
            best_odds=best, best_source=best_source,
            other_odds={s: o for s, o in by_source.items() if s != best_source},
            p_streak=p_streak, p_model=p_model, p_market=p_market, expected=expected, home_id=home_id,
            away_id=away_id, subject_id=sid, team_id=team_id,
            league=getattr(snap, "team_league", {}).get(home_id) if hasattr(snap, "team_league") else None,
            method="model" if use_model else "streak"))

    picks.sort(key=lambda x: -x.ev)
    if st.best_line_only:
        seen, best_only = set(), []
        for pk in picks:          # sorted by EV: the first one of each market is its best line
            if pk.market_key() not in seen:
                seen.add(pk.market_key())
                best_only.append(pk)
        picks[:] = best_only
    return picks


def quote_model_prob(q: Quote, res: Resolver, models: ModelSet) -> float | None:
    """Model probability of a bookmaker's quote (over or under), None if it cannot be modelled."""
    if not ((q.scope == TEAM and q.stat in TEAM_STATS) or (q.scope == PLAYER and q.stat in PLAYER_STATS)):
        return None
    if q.line % 1 != 0.5:
        return None
    loc = res.locate(q)
    if not loc:
        return None
    home_id, away_id, sid, team_id = loc
    is_home = team_id == home_id
    opp = away_id if is_home else home_id
    p = models.prob(q.scope, q.stat, sid, team_id, opp, is_home, int(round(q.line + 0.5)))
    return p if q.side == OVER else 1 - p


def todays(picks: list[StreakPick], day, min_ev: float) -> list[StreakPick]:
    return [p for p in picks if p.local_date() == day and p.ev >= min_ev]
