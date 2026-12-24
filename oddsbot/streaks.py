"""The two kinds of pick, LaLiga only.

1. Model picks: the situational model (model.py: venue, opponent, recent form, recalibrated
   with its own backtest) estimates the probability of every "over" line; a pick needs
     * a streak: it happened in >= min_hit_rate of the last 20 LaLiga matches (12/20)
     * estimated ("fair") odds of at most max_est_odds (2.00)
     * EV = best odds x probability - 1 of at least list_min_ev (+10 %)
2. Out-of-market prices: one bookmaker pays clearly more than the others for the same line;
   the fair price is what 2+ OTHER bookmakers say, with their margin removed. They also need
   the streak (12/20) and the model must agree that the price is good (EV >= 0).

Every pick carries a stake by EV level (10 / 15 / 20 EUR).
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from zoneinfo import ZoneInfo

from .history import Snapshot
from .model import ModelSet, ModelSettings
from .models import (CARDS, CORNERS, FOULS_COMMITTED, FOULS_WON, PLAYER, SHOTS, SHOTS_ON_TARGET,
                     TEAM, UNDER, Quote, book_group)
from .names import same_player, team_similarity

MADRID = ZoneInfo("Europe/Madrid")
TEAM_STATS = {SHOTS, SHOTS_ON_TARGET, CORNERS, CARDS, FOULS_COMMITTED}
PLAYER_STATS = {SHOTS, SHOTS_ON_TARGET, FOULS_COMMITTED, FOULS_WON}
MODEL = "model"
OUTLIER = "outlier"


@dataclass
class StreakSettings:
    window: int = 20               # streak: last N LaLiga matches
    min_games: int = 10            # teams need this many matches
    player_min_games: int = 14     # players: matches of 60+ minutes
    min_hit_rate: float = 0.60     # 12/20
    player_min_minutes: int = 60
    max_est_odds: float = 2.00     # fair odds at most 2.00 (probability 50 %+)
    min_odds: float = 1.18
    max_odds: float = 6.0
    list_min_ev: float = 0.10      # /rachas
    alert_min_ev: float = 0.25     # automatic Telegram alert
    alert_min_books: int = 2       # alerts only when 2+ bookmakers price the line
    min_team_match: float = 75.0
    calibrate: bool = True
    stake_levels: list = field(default_factory=lambda: [[0.20, 10], [0.35, 15], [None, 20]])
    # out-of-market prices
    outliers: bool = True
    outlier_min_others: int = 2    # the fair price needs 2+ other bookmakers
    outlier_min_ev: float = 0.15   # best price at least 15 % above the others' fair price
    outlier_max_odds: float = 5.0
    outlier_margin: float = 1.07   # margin removed from over-only prices
    outlier_require_streak: bool = True   # same streak as model picks (12/20)
    outlier_model_min_ev: float = 0.0     # the model must also see EV >= 0 at that price
    # bookmakers where you bet (config: bet_at); the others only count for the market price
    bet_books: tuple = ()                 # empty: all of them

    @classmethod
    def from_cfg(cls, cfg: dict) -> "StreakSettings":
        s = dict(cfg.get("picks") or cfg.get("streaks") or {})
        for k, v in (cfg.get("out_of_market") or {}).items():
            s["outliers" if k == "enabled" else f"outlier_{k}"] = v
        if "stakes" in cfg:
            s["stake_levels"] = [[lvl.get("up_to_ev"), lvl["eur"]] for lvl in cfg["stakes"]]
        if cfg.get("bet_at"):
            s["bet_books"] = tuple(str(b) for b in cfg["bet_at"])
        return cls(**{k: v for k, v in s.items() if k in cls.__dataclass_fields__})


LEAGUE_NAMES = {"esp.1": "LaLiga", "eng.1": "Premier League", "ita.1": "Serie A", "ger.1": "Bundesliga",
                "fra.1": "Ligue 1", "eng.2": "Championship"}


def _settings_kwargs(raw: dict) -> dict:
    """config keys (picks: / out_of_market: / stakes:) -> StreakSettings field names."""
    out = {}
    for k, v in raw.items():
        if k == "stakes":
            out["stake_levels"] = [[lvl.get("up_to_ev"), lvl["eur"]] for lvl in v]
        elif k == "out_of_market":
            for kk, vv in v.items():
                out["outliers" if kk == "enabled" else f"outlier_{kk}"] = vv
        else:
            out[k] = v
    names = {f.name for f in fields(StreakSettings)}
    return {k: v for k, v in out.items() if k in names}


class Rules:
    """The settings of each league: the common ones (picks:, out_of_market:, stakes:) with the
    league's own `rules:` from config.yaml on top."""

    def __init__(self, base: StreakSettings, overrides: dict | None = None):
        self.base = base
        self.overrides = overrides or {}         # ESPN code -> {setting: value}
        self._cache: dict = {}

    @classmethod
    def from_cfg(cls, cfg: dict) -> "Rules":
        overrides = {lg.get("espn", "esp.1"): _settings_kwargs(lg.get("rules") or {})
                     for lg in cfg.get("leagues") or [] if lg.get("rules")}
        return cls(StreakSettings.from_cfg(cfg), overrides)

    def get(self, league: str | None) -> StreakSettings:
        if league not in self._cache:
            self._cache[league] = replace(self.base, **self.overrides.get(league, {}))
        return self._cache[league]

    def with_league(self, league: str, **changes) -> "Rules":
        """A copy where one league uses other values (simulation of other strategies)."""
        overrides = {k: dict(v) for k, v in self.overrides.items()}
        overrides.setdefault(league, {}).update(changes)
        return Rules(self.base, overrides)


def as_rules(st) -> Rules:
    return st if isinstance(st, Rules) else Rules(st)


def stake_for(ev: float, st: StreakSettings) -> float:
    """10 EUR up to +20 % EV, 15 EUR up to +35 %, 20 EUR above (config: stakes)."""
    for up_to, eur in st.stake_levels:
        if up_to is None or ev <= up_to:
            return float(eur)
    return float(st.stake_levels[-1][1])


@dataclass
class StreakPick:
    event_key: str
    home: str
    away: str
    start: datetime
    scope: str
    subject: str            # team or player, as displayed
    stat: str
    line: float
    hits: int
    n: int
    run: int                # current consecutive hits
    p: float                # probability used for EV: model (model picks) or other bookmakers (outliers)
    best_odds: float
    best_source: str
    other_odds: dict = field(default_factory=dict)   # source -> odds for the same line
    p_streak: float | None = None
    p_model: float | None = None
    p_market: float | None = None                    # other bookmakers, margin removed
    expected: float | None = None                    # model's expected count
    home_id: int | None = None
    away_id: int | None = None
    subject_id: int | None = None
    team_id: int | None = None
    league: str | None = "esp.1"
    method: str = MODEL                              # MODEL or OUTLIER
    lineup: bool | None = None                       # players: True starter, False not, None unknown
    stake: float = 10.0
    number: int = 0                                  # position in the last /rachas list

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
    """compute()'s picks, plus the best current price of every line (for the closing price)."""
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


class Resolver:
    """Map bookmaker team / player names to ESPN ids (teams: only within the match's league)."""

    def __init__(self, snap: Snapshot, st: StreakSettings, league_codes: dict | None = None):
        self.snap, self.st = snap, st
        self.league_codes = league_codes or {}          # bookmaker league name ("Serie A") -> ESPN code
        self._team_cache: dict = {}
        self._player_cache: dict = {}

    def team(self, name: str, league_name: str = ""):
        code = self.league_codes.get(league_name)
        key = (name, code)
        if key not in self._team_cache:
            team_league = getattr(self.snap, "team_league", None) or {}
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


def _match_league(snap, row) -> str | None:
    m = snap.matches.get(row.get("event_id"))
    return row.get("league") or (m or {}).get("league")


def _in_league(snap, row, league: str | None) -> bool:
    if league is None:
        return True
    lg = _match_league(snap, row)
    return lg is None or lg == league          # unknown league: counts


def player_values(snap, pid, stat, st: StreakSettings, before: float | None = None,
                  league: str | None = None) -> list[int]:
    """His counts in 60+ minute matches, newest first. With `league`, only matches of that
    league: a player who has just arrived from another league starts his streak again."""
    rows = [r for r in snap.player_rows.get(pid, []) if r["minutes"] >= st.player_min_minutes
            and (before is None or r["ts"] < before)
            and _in_league(snap, r, league)]
    return [r[stat] for r in rows if r.get(stat) is not None][:st.window]


def team_values(snap, tid, stat, st: StreakSettings, before: float | None = None,
                league: str | None = None) -> list[int]:
    """Newest first. With `league`, only matches of that league: a team just promoted
    does not carry its Championship numbers into the Premier League."""
    return [r[stat] for r in snap.team_series.get(tid, [])
            if r.get(stat) is not None and (before is None or r["ts"] < before)
            and _in_league(snap, r, league)][:st.window]


def bettable_prices(by_source: dict, st: StreakSettings) -> dict:
    """Only the bookmakers where you bet can give the price of a pick."""
    if not st.bet_books:
        return by_source
    return {s: o for s, o in by_source.items() if s in st.bet_books}


def independent_others(by_source: dict, best_source: str) -> dict:
    """The other bookmakers' prices, one per price feed: Marca and Versus (one feed) count
    once, and the best bookmaker's own sister brands do not count at all."""
    own = book_group(best_source)
    out: dict = {}
    for s, o in sorted(by_source.items(), key=lambda kv: -kv[1]):
        g = book_group(s)
        if s == best_source or g == own or any(book_group(x) == g for x in out):
            continue
        out[s] = o          # the feed's highest price: the most conservative fair price
    return out


def fair_prob(over: float, under: float | None, margin: float) -> float:
    """A bookmaker's own probability for an over, its margin removed."""
    if under:
        return (1 / over) / (1 / over + 1 / under)
    return min((1 / over) / margin, 0.99)


@dataclass
class LineInfo:
    """What the bot knows about one line besides its prices (names, kick-off, team of the subject)."""
    event_key: str
    start: datetime
    home: str
    away: str
    subject: str
    team_id: int


def gather(quotes: list[Quote], res: Resolver, now: datetime):
    """Every bookmaker's price under the ESPN ids of match and team / player, so that
    "Oyarzabal, Mikel" (bwin) and "M. Oyarzabal" (Winamax) are one single line.
    Returns (overs, unders, info): {line key: {source: odds}}, same for unders, {line key: LineInfo}.
    Line key: (home_id, away_id, Madrid date, scope, subject id, stat, line)."""
    overs: dict = defaultdict(dict)
    unders: dict = defaultdict(dict)
    info: dict = {}
    for q in quotes:
        if q.event.start <= now:
            continue
        if not ((q.scope == TEAM and q.stat in TEAM_STATS) or (q.scope == PLAYER and q.stat in PLAYER_STATS)):
            continue
        if q.line % 1 != 0.5:
            continue
        loc = res.locate(q)
        if not loc:
            continue
        home_id, away_id, sid, team_id = loc
        day = q.event.start.astimezone(MADRID).date()
        gk = (home_id, away_id, day, q.scope, sid, q.stat, q.line)
        book = unders if q.side == UNDER else overs
        book[gk][q.source] = max(book[gk].get(q.source, 0), q.odds)
        if gk not in info:
            subject = q.subject if q.scope == PLAYER else (q.event.home if q.subject == "home" else q.event.away)
            info[gk] = LineInfo(q.event.key, q.event.start, q.event.home, q.event.away, subject, team_id)
    return overs, unders, info


def compute(quotes: list[Quote], snap: Snapshot, st, now: datetime,
            ms: ModelSettings | None = None, models: ModelSet | None = None,
            league_codes: dict | None = None) -> PickList:
    """Model picks and out-of-market prices, best line per team/player and market, by EV.
    st: StreakSettings (same rules everywhere) or Rules (rules per league)."""
    rules = as_rules(st)
    st = rules.base
    res = Resolver(snap, st, league_codes)
    if models is None:
        models = ModelSet(snap, ms or ModelSettings(player_min_minutes=st.player_min_minutes))
    overs, unders, info = gather(quotes, res, now)
    return evaluate(overs, unders, info, snap, rules, models)


def evaluate(overs: dict, unders: dict, info: dict, snap: Snapshot, st, models: ModelSet,
             before: float | None = None) -> PickList:
    """The picks of a set of lines. st: StreakSettings or Rules (per league).
    before: only use matches played before this time (simulation)."""
    rules = as_rules(st)
    team_league = getattr(snap, "team_league", None) or {}
    picks = PickList()
    picks.prices = {}
    for gk, by_source in overs.items():
        bettable = bettable_prices(by_source, rules.base)
        if not bettable:
            continue
        h, a, d, sc, sid, stt, ln = gk
        picks.prices[f"{h}-{a}-{d:%Y%m%d}|{sc}|{sid}|{stt}|{ln}"] = max(bettable.values())
        home_id, away_id, _, scope, sid, stat, line = gk
        league = team_league.get(home_id) or "esp.1"
        st = rules.get(league)
        li = info[gk]
        team_id = li.team_id
        is_home = team_id == home_id
        opp = away_id if is_home else home_id
        if scope == TEAM:
            values = team_values(snap, sid, stat, st, before, league=league)
            display = snap.team_names.get(sid, li.subject)
            min_games = st.min_games
        else:
            values = player_values(snap, sid, stat, st, before, league=league)
            display = snap.player_names.get(sid, li.subject)
            min_games = st.player_min_games
        threshold = int(round(line + 0.5))
        hits, run = count(values, threshold)
        n = len(values)
        best_source = max(bettable, key=bettable.get)
        best = bettable[best_source]
        others = independent_others(by_source, best_source)
        fair_others = [fair_prob(o, unders.get(gk, {}).get(s), st.outlier_margin) for s, o in others.items()]
        p_market = statistics.median(fair_others) if fair_others else None
        p_model = expected = None
        if n:
            expected = models.expected(scope, stat, sid, team_id, opp, is_home)
            p_model = models.prob(scope, stat, sid, team_id, opp, is_home, threshold)
        common = dict(event_key=li.event_key, home=snap.team_names.get(home_id, li.home),
                      away=snap.team_names.get(away_id, li.away), start=li.start, scope=scope,
                      subject=display, stat=stat, line=line, hits=hits, n=n, run=run,
                      best_odds=best, best_source=best_source, other_odds=others,
                      p_streak=(hits + 2) / (n + 4) if n else None, p_model=p_model, p_market=p_market,
                      expected=expected, home_id=home_id, away_id=away_id, subject_id=sid, team_id=team_id,
                      league=league)
        if not (st.min_odds <= best <= st.max_odds):
            continue

        # 1. model pick: streak + model probability
        if p_model is not None and n >= min_games and hits / n >= st.min_hit_rate \
                and 1 / p_model <= st.max_est_odds:
            pk = StreakPick(p=p_model, method=MODEL, **common)
            if pk.ev >= st.list_min_ev:
                pk.stake = stake_for(pk.ev, st)
                picks.append(pk)
                continue

        # 2. out of market: the other bookmakers' own price says this one pays too much,
        #    with a real streak and the model agreeing
        streak_ok = n >= min_games and hits / n >= st.min_hit_rate
        model_ok = p_model is not None and best * p_model - 1 >= st.outlier_model_min_ev
        if st.outliers and len(fair_others) >= st.outlier_min_others and best <= st.outlier_max_odds \
                and 1 / p_market <= st.max_est_odds and model_ok \
                and (streak_ok or not st.outlier_require_streak):
            pk = StreakPick(p=p_market, method=OUTLIER, **common)
            if pk.ev >= st.outlier_min_ev:
                pk.stake = stake_for(pk.ev, st)
                picks.append(pk)

    picks.sort(key=lambda x: -x.ev)
    seen, best_only = set(), []
    for pk in picks:          # sorted by EV: the first one of each market is its best line
        if pk.market_key() not in seen:
            seen.add(pk.market_key())
            best_only.append(pk)
    picks[:] = best_only
    return picks


def is_alert(pk: StreakPick, st) -> bool:
    """Pushed to Telegram automatically? st: StreakSettings or Rules (per league)."""
    if isinstance(st, Rules):
        st = st.get(pk.league)
    if pk.method == OUTLIER:
        return pk.ev >= max(st.alert_min_ev, st.outlier_min_ev)
    return pk.ev >= st.alert_min_ev and 1 + len(pk.other_odds) >= st.alert_min_books


def todays(picks: list[StreakPick], day) -> list[StreakPick]:
    return [p for p in picks if p.local_date() == day]
