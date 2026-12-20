"""Situational estimate: how many shots / corners / fouls ... to expect in THIS match.

Teams (multiplicative ratings, the usual approach for football counts):

    expected = league average at that venue × team's "for" rating × opponent's "against" rating

    e.g. Betis shots away at Athletic = average shots of an away side
                                        × how much Betis shoots (vs the average)
                                        × how much Athletic lets opponents shoot (vs the average)

  * ratings are fitted on all stored LaLiga matches, recent ones weigh more (half-life in days)
  * a few "average" pseudo-matches pull every rating toward 1, so 6 matches are not trusted blindly
  * three passes, so that a team that played strong opponents is not under-rated
  * goalkeeper saves are a team count like any other (for = keeper/defence, against = opponent attack)

Players: rate per 90 minutes in his 60+ minute matches × his usual minutes × how this
opponent and venue change his team's count (shots / fouls committed) or the opponent's
fouls (fouls won). Goalkeepers use their team's expected saves.

Counts are turned into P(X >= k) with a distribution whose spread is measured on the data:
negative binomial if counts vary more than Poisson (corners, cards), binomial if less.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass

from .models import (CARDS, CORNERS, FOULS_COMMITTED, FOULS_TOTAL, FOULS_WON, SAVES, SHOTS,
                     SHOTS_ON_TARGET, TEAM)

TEAM_MODEL_STATS = (SHOTS, SHOTS_ON_TARGET, CORNERS, CARDS, FOULS_COMMITTED, SAVES)
PLAYER_MODEL_STATS = (SHOTS, SHOTS_ON_TARGET, FOULS_WON, FOULS_COMMITTED, FOULS_TOTAL)


def player_stat(row: dict, stat: str) -> int:
    """A player's count in one match; fouls_total = committed + won."""
    if stat == FOULS_TOTAL:
        return (row.get(FOULS_COMMITTED) or 0) + (row.get(FOULS_WON) or 0)
    return row.get(stat) or 0
DAY = 86400.0


@dataclass
class ModelSettings:
    half_life_days: float = 150.0     # a match 5 months old counts half
    max_age_days: float = 500.0       # older matches are ignored
    prior_matches: float = 5.0        # team ratings: pseudo-matches at the league average
    player_prior_matches: float = 3.0
    player_min_minutes: int = 60
    iterations: int = 3

    @classmethod
    def from_cfg(cls, cfg: dict) -> "ModelSettings":
        s = cfg.get("model") or (cfg.get("streaks") or {}).get("model") or {}
        out = cls(**{k: v for k, v in s.items() if k in cls.__dataclass_fields__})
        picks = cfg.get("picks") or cfg.get("streaks") or {}
        out.player_min_minutes = picks.get("player_min_minutes", out.player_min_minutes)
        return out


# ---------------------------------------------------------------- distributions
def prob_at_least(k: int, lam: float, phi: float = 1.0) -> float:
    """P(X >= k) for a count with mean lam and variance phi * lam."""
    if k <= 0:
        return 1.0
    if lam <= 0:
        return 0.0
    if phi > 1.02:                                    # negative binomial
        r = lam / (phi - 1.0)
        p = r / (r + lam)
        term = p ** r                                 # P(0)
        cdf = term
        for i in range(1, k):
            term *= (i - 1 + r) / i * (1 - p)
            cdf += term
    elif phi < 0.98:                                  # binomial with the same mean and variance
        n = max(int(round(lam / (1.0 - phi))), k)
        p = min(lam / n, 1.0)
        term = (1 - p) ** n
        cdf = term
        for i in range(1, k):
            term *= (n - i + 1) / i * p / (1 - p) if p < 1 else 0.0
            cdf += term
    else:                                             # Poisson
        term = math.exp(-lam)
        cdf = term
        for i in range(1, k):
            term *= lam / i
            cdf += term
    return min(max(1.0 - cdf, 0.0), 1.0)


def _weight(age_seconds: float, ms: ModelSettings) -> float:
    days = age_seconds / DAY
    if days < 0 or days > ms.max_age_days:
        return 0.0
    return 0.5 ** (days / ms.half_life_days)


def _dispersion(pairs: list[tuple[float, float, float]]) -> float:
    """phi = sum w (x - lam)^2 / sum w lam, kept within sensible limits."""
    num = sum(w * (x - lam) ** 2 for x, lam, w in pairs)
    den = sum(w * lam for x, lam, w in pairs)
    return min(max(num / den, 0.6), 3.0) if den > 0 else 1.0


# ---------------------------------------------------------------- teams
class TeamModel:
    """Ratings of one league (league=None: every stored match, used by the tests)."""

    def __init__(self, snap, ms: ModelSettings | None = None, as_of: float | None = None,
                 league: str | None = None):
        self.ms = ms or ModelSettings()
        self.league = league
        rows = []
        latest = 0
        for series in snap.team_series.values():
            for r in series:
                if "opp" not in r or (as_of is not None and r["ts"] >= as_of):
                    continue
                if league is not None and r.get("league", league) != league:
                    continue
                rows.append(r)
                latest = max(latest, r["ts"])
        now = as_of if as_of is not None else latest
        self.n_rows = len(rows)
        self.mu: dict = {}            # stat -> {True: home avg, False: away avg, None: overall}
        self.att: dict = {}           # stat -> team -> rating
        self.dfn: dict = {}           # stat -> team -> rating (what it concedes)
        self.phi: dict = {}
        weighted = [(r, _weight(now - r["ts"], self.ms)) for r in rows]
        weighted = [(r, w) for r, w in weighted if w > 0]
        for stat in TEAM_MODEL_STATS:
            self._fit(stat, [(r, w) for r, w in weighted if r.get(stat) is not None])

    def _fit(self, stat: str, data: list) -> None:
        mu = {}
        for venue in (True, False):
            sw = sum(w for r, w in data if r["is_home"] == venue)
            sx = sum(w * r[stat] for r, w in data if r["is_home"] == venue)
            mu[venue] = sx / sw if sw else 0.0
        sw = sum(w for _, w in data)
        mu[None] = sum(w * r[stat] for r, w in data) / sw if sw else 0.0
        self.mu[stat] = mu
        att: dict = defaultdict(lambda: 1.0)
        dfn: dict = defaultdict(lambda: 1.0)
        k = self.ms.prior_matches * mu[None]
        for _ in range(self.ms.iterations):
            num, den = defaultdict(float), defaultdict(float)
            for r, w in data:
                num[r["team_id"]] += w * r[stat]
                den[r["team_id"]] += w * mu[r["is_home"]] * dfn[r["opp"]]
            att = defaultdict(lambda: 1.0, {t: (num[t] + k) / (den[t] + k) for t in num})
            num, den = defaultdict(float), defaultdict(float)
            for r, w in data:
                num[r["opp"]] += w * r[stat]
                den[r["opp"]] += w * mu[r["is_home"]] * att[r["team_id"]]
            dfn = defaultdict(lambda: 1.0, {t: (num[t] + k) / (den[t] + k) for t in num})
        self.att[stat], self.dfn[stat] = att, dfn
        phi = _dispersion([(r[stat], self._lam(stat, r["team_id"], r["opp"], r["is_home"]), w) for r, w in data])
        # the fitted ratings absorb part of the noise: correct for the number of parameters
        n, params = len(data), 2 * len(att) + 2
        self.phi[stat] = min(phi * n / (n - params), 3.0) if n > 2 * params else phi

    def _lam(self, stat, team, opp, home: bool) -> float:
        return self.mu[stat][home] * self.att[stat][team] * self.dfn[stat][opp]

    def expected(self, stat: str, team, opp, home: bool) -> float:
        if not self.mu.get(stat) or not self.mu[stat][None]:
            return 0.0
        return self._lam(stat, team, opp, home)

    def prob(self, stat: str, team, opp, home: bool, threshold: int) -> float:
        lam = self.expected(stat, team, opp, home)
        return prob_at_least(threshold, lam, self.phi.get(stat, 1.0)) if lam > 0 else 0.0

    def situation(self, stat: str, team, opp, home: bool) -> float:
        """How much this venue and opponent change the team's usual count (1.0 = no change)."""
        mu = self.mu.get(stat)
        if not mu or not mu[None]:
            return 1.0
        return mu[home] / mu[None] * self.dfn[stat][opp]


# ---------------------------------------------------------------- players
class PlayerModel:
    def __init__(self, snap, team_model: TeamModel | None = None, ms: ModelSettings | None = None,
                 as_of: float | None = None):
        self.ms = ms or ModelSettings()
        self.tm = team_model
        latest = max((r["ts"] for rows in snap.player_rows.values() for r in rows), default=0)
        now = as_of if as_of is not None else latest
        self.agg: dict = {}           # pid -> {"w", "n90", "min", stat: weighted count}
        tot = defaultdict(float)
        for pid, rows in snap.player_rows.items():
            a = defaultdict(float)
            for r in rows:
                if r["minutes"] < self.ms.player_min_minutes or (as_of is not None and r["ts"] >= as_of):
                    continue
                # all his stored matches, unweighted: his long-run level (a role hardly changes)
                a["c90"] += r["minutes"] / 90.0
                for stat in PLAYER_MODEL_STATS:
                    a["c_" + stat] += player_stat(r, stat)
                w = _weight(now - r["ts"], self.ms)
                if w <= 0:
                    continue
                a["w"] += w
                a["n90"] += w * r["minutes"] / 90.0
                a["min"] += w * r["minutes"]
                for stat in PLAYER_MODEL_STATS:
                    a[stat] += w * player_stat(r, stat)
            if a:
                self.agg[pid] = a
                for key, v in a.items():
                    tot[key] += v
        self.league_rate = {s: (tot["c_" + s] / tot["c90"] if tot["c90"] else 0.0) for s in PLAYER_MODEL_STATS}
        # spread of player counts around their own average rate
        self.phi = {}
        for stat in PLAYER_MODEL_STATS:
            pairs = []
            for pid, a in self.agg.items():
                rate = self._rate(pid, stat)
                for r in snap.player_rows[pid]:
                    if r["minutes"] >= self.ms.player_min_minutes and (as_of is None or r["ts"] < as_of):
                        w = _weight(now - r["ts"], self.ms)
                        if w > 0:
                            pairs.append((player_stat(r, stat), rate * r["minutes"] / 90.0, w))
            self.phi[stat] = _dispersion(pairs)

    def _rate(self, pid, stat) -> float:
        """Recent form (weighted) pulled toward HIS OWN long-run rate, not the league's:
        a goalkeeper with 0 fouls in 60 matches must not be pulled toward an average player.
        The long-run rate itself is pulled only slightly (1 match) toward the league."""
        a = self.agg.get(pid)
        if not a:
            return self.league_rate[stat]
        career = (a["c_" + stat] + self.league_rate[stat]) / (a["c90"] + 1.0)
        k = self.ms.player_prior_matches
        return (a[stat] + k * career) / (a["n90"] + k)

    def usual_minutes(self, pid) -> float:
        a = self.agg.get(pid)
        return a["min"] / a["w"] if a and a["w"] else 85.0

    def expected(self, stat: str, pid, team, opp, home: bool, tm: TeamModel | None = None) -> float:
        tm = tm or self.tm
        if stat == SAVES:                       # goalkeeper: his team's saves
            return tm.expected(SAVES, team, opp, home)
        if stat == FOULS_TOTAL:                 # committed + won, each with its own situation
            return (self.expected(FOULS_COMMITTED, pid, team, opp, home, tm)
                    + self.expected(FOULS_WON, pid, team, opp, home, tm))
        base = self._rate(pid, stat) * self.usual_minutes(pid) / 90.0
        if stat == FOULS_WON:                   # depends on how many fouls the opponent commits
            mu = tm.mu.get(FOULS_COMMITTED)
            factor = (mu[not home] / mu[None] * tm.att[FOULS_COMMITTED][opp]) if mu and mu[None] else 1.0
        else:                                   # shots / fouls committed follow his team's count
            factor = tm.situation(stat, team, opp, home)
        return base * factor

    def prob(self, stat: str, pid, team, opp, home: bool, threshold: int, tm: TeamModel | None = None) -> float:
        tm = tm or self.tm
        lam = self.expected(stat, pid, team, opp, home, tm)
        phi = tm.phi.get(SAVES, 1.0) if stat == SAVES else self.phi.get(stat, 1.0)
        return prob_at_least(threshold, lam, phi)


# ---------------------------------------------------------------- everything together
class ModelSet:
    """Team ratings per league + one player model + calibration, built once per history update."""

    def __init__(self, snap, ms: ModelSettings | None = None, calibration=None, as_of: float | None = None):
        self.snap, self.ms, self.as_of = snap, ms or ModelSettings(), as_of
        self.calibration = calibration
        self._teams: dict = {}
        self._players = None

    @property
    def players(self) -> PlayerModel:
        if self._players is None:                 # built on first use (the team-only tuning skips it)
            self._players = PlayerModel(self.snap, None, self.ms, self.as_of)
        return self._players

    def team_model(self, league: str | None) -> TeamModel:
        if league not in self._teams:
            self._teams[league] = TeamModel(self.snap, self.ms, self.as_of, league)
        return self._teams[league]

    def league_of(self, team_id) -> str | None:
        return self.snap.team_league.get(team_id) if hasattr(self.snap, "team_league") else None

    def expected(self, scope: str, stat: str, sid, team, opp, home: bool) -> float:
        tm = self.team_model(self.league_of(team))
        if scope == TEAM:
            return tm.expected(stat, team, opp, home)
        return self.players.expected(stat, sid, team, opp, home, tm)

    def raw_prob(self, scope: str, stat: str, sid, team, opp, home: bool, threshold: int) -> float:
        tm = self.team_model(self.league_of(team))
        if scope == TEAM:
            return tm.prob(stat, team, opp, home, threshold)
        return self.players.prob(stat, sid, team, opp, home, threshold, tm)

    def prob(self, scope: str, stat: str, sid, team, opp, home: bool, threshold: int) -> float:
        p = self.raw_prob(scope, stat, sid, team, opp, home, threshold)
        if self.calibration is not None:
            p = self.calibration.apply("equipos" if scope == TEAM else "jugadores", stat, p)
        return p
