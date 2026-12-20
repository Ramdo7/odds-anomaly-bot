"""Match history (LaLiga, Premier, Serie A, Bundesliga, Ligue 1) from ESPN's public API, in SQLite.

SofaScore blocks data-centre IPs, ESPN does not; their numbers agree (33 of 34 players
identical in Barcelona - Real Sociedad, 19/12/2026). ESPN has no per-player tackles.

* Season fixture list: sports.core.api.espn.com/.../leagues/esp.1/seasons/<year>/types/1/events
* One match:           site.api.espn.com/.../soccer/esp.1/summary?event=<id>

Each finished match is downloaded once; matches not played yet are remembered with their
date and only asked for again after kick-off.

Team stats  : shots, shots on target, corners, cards (yellow + red), fouls committed, saves
Player stats: minutes, shots, shots on target, fouls won, fouls committed

ESPN's per-goalkeeper saves are unreliable (1 instead of 4 for Joan García on 19/12/2026),
so goalkeeper markets use the team's saves in the matches that goalkeeper played.
"""
from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .models import CARDS, CORNERS, FOULS_COMMITTED, FOULS_WON, SAVES, SHOTS, SHOTS_ON_TARGET

log = logging.getLogger(__name__)

CORE = "https://sports.core.api.espn.com/v2/sports/soccer/leagues/{league}/seasons/{year}/types/1/events"
SITE = "https://site.api.espn.com/apis/site/v2/sports/soccer/{league}/summary"
SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/soccer/{league}/scoreboard"

TEAM_KEYS = {"totalShots": SHOTS, "shotsOnTarget": SHOTS_ON_TARGET, "wonCorners": CORNERS,
             "foulsCommitted": FOULS_COMMITTED, "saves": SAVES}
SCHEMA_VERSION = "3"     # bump when tables change: the history is rebuilt once (3: several leagues)
PLAYER_KEYS = {"totalShots": SHOTS, "shotsOnTarget": SHOTS_ON_TARGET,
               "foulsSuffered": FOULS_WON, "foulsCommitted": FOULS_COMMITTED}
_EVENT_ID = re.compile(r"/events/(\d+)")
_MINUTE = re.compile(r"(\d+)")

SCHEMA = """
CREATE TABLE IF NOT EXISTS hist_matches (
    event_id INTEGER PRIMARY KEY, season_id INTEGER, ts INTEGER,
    home_id INTEGER, home_name TEXT, away_id INTEGER, away_name TEXT, ok INTEGER, league TEXT
);
CREATE TABLE IF NOT EXISTS hist_team (
    event_id INTEGER, team_id INTEGER, ts INTEGER,
    shots INTEGER, shots_on_target INTEGER, corners INTEGER, cards INTEGER,
    fouls_committed INTEGER, saves INTEGER,
    PRIMARY KEY (event_id, team_id)
);
CREATE TABLE IF NOT EXISTS hist_player (
    event_id INTEGER, player_id INTEGER, team_id INTEGER, ts INTEGER, name TEXT, minutes INTEGER,
    shots INTEGER, shots_on_target INTEGER, fouls_won INTEGER, fouls_committed INTEGER, tackles INTEGER,
    PRIMARY KEY (event_id, player_id)
);
CREATE TABLE IF NOT EXISTS hist_pending (event_id INTEGER PRIMARY KEY, season_id INTEGER, ts INTEGER, league TEXT);
CREATE TABLE IF NOT EXISTS hist_meta (key TEXT PRIMARY KEY, value TEXT);
"""


def _num(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _minute(play: dict) -> int | None:
    m = _MINUTE.search(((play or {}).get("clock") or {}).get("displayValue", ""))
    return int(m.group(1)) if m else None


def player_minutes(p: dict, full: int = 90) -> int:
    """Minutes played, from the starter flag and substitution minutes ("56'", "90'+3'")."""
    subs = [_minute(x) for x in p.get("plays") or [] if x.get("substitution")]
    subs = sorted(m for m in subs if m is not None)
    if p.get("starter"):
        return min(subs[0], full) if p.get("subbedOut") and subs else full
    if p.get("subbedIn") and subs:
        start = subs[0]
        end = subs[1] if p.get("subbedOut") and len(subs) > 1 else full
        return max(0, min(end, full) - min(start, full))
    return 0


def parse_lineup(data: dict) -> dict | None:
    """{player_id: True if starter} once ESPN publishes the line-ups (about an hour before), else None."""
    out = {}
    for roster in (data or {}).get("rosters") or []:
        for p in roster.get("roster") or []:
            if p.get("athlete", {}).get("id"):
                out[_num(p["athlete"]["id"])] = bool(p.get("starter"))
    return out if sum(out.values()) >= 20 else None       # both XIs announced


def parse_summary(data: dict) -> dict | None:
    """One ESPN match summary -> match info + team rows + player rows (None if unusable)."""
    comp = ((data.get("header") or {}).get("competitions") or [{}])[0]
    status = (comp.get("status") or {}).get("type") or {}
    teams = {c.get("homeAway"): c for c in comp.get("competitors", [])}
    if "home" not in teams or "away" not in teams or not comp.get("date"):
        return None
    ts = int(datetime.fromisoformat(comp["date"].replace("Z", "+00:00")).timestamp())
    info = {"ts": ts, "completed": bool(status.get("completed")),
            "home_id": _num(teams["home"].get("id")), "home_name": teams["home"]["team"]["displayName"],
            "away_id": _num(teams["away"].get("id")), "away_name": teams["away"]["team"]["displayName"],
            "teams": {}, "players": []}
    if not info["completed"]:
        return info
    for t in (data.get("boxscore") or {}).get("teams", []):
        stats = {s.get("name"): s.get("displayValue") for s in t.get("statistics") or []}
        if "totalShots" not in stats:
            continue
        row = {stat: _num(stats.get(key)) for key, stat in TEAM_KEYS.items()}
        row[CARDS] = _num(stats.get("yellowCards")) + _num(stats.get("redCards"))
        info["teams"][_num(t["team"]["id"])] = row
    for roster in data.get("rosters") or []:
        team_id = _num((roster.get("team") or {}).get("id"))
        for p in roster.get("roster") or []:
            minutes = player_minutes(p)
            if minutes <= 0:
                continue
            st = {s.get("name"): s.get("value") for s in p.get("stats") or []}
            row = {"player_id": _num(p["athlete"]["id"]), "name": p["athlete"].get("displayName", ""),
                   "team_id": team_id, "minutes": minutes}
            row.update({stat: _num(st.get(key)) for key, stat in PLAYER_KEYS.items()})
            info["players"].append(row)
    return info


@dataclass
class Snapshot:
    """Everything the streak calculator needs, loaded in memory once per cycle."""
    team_names: dict = field(default_factory=dict)                       # team_id -> name
    team_series: dict = field(default_factory=lambda: defaultdict(list))  # team_id -> [row] newest first
    player_rows: dict = field(default_factory=lambda: defaultdict(list))  # player_id -> [row] newest first
    player_names: dict = field(default_factory=dict)                     # player_id -> name
    team_players: dict = field(default_factory=lambda: defaultdict(set))  # team_id -> {player_id}
    team_match: dict = field(default_factory=dict)                       # (event_id, team_id) -> row
    matches: dict = field(default_factory=dict)                          # event_id -> {ts, home_id, away_id, league}
    team_league: dict = field(default_factory=dict)                      # team_id -> league of its latest match
    event_players: dict = field(default_factory=lambda: defaultdict(list))  # event_id -> [player row]


def find_match(snap: Snapshot, home_id: int, away_id: int, kickoff_ts: float, tol: float = 8 * 3600):
    """ESPN event id of a finished match between these teams around that kick-off, if stored."""
    for eid, m in snap.matches.items():
        if m["home_id"] == home_id and m["away_id"] == away_id and abs(m["ts"] - kickoff_ts) <= tol:
            return eid
    return None


def current_season(now: datetime | None = None) -> int:
    """ESPN names a season by the year it starts (2026 = 2026/27)."""
    now = now or datetime.now(timezone.utc)
    return now.year if now.month >= 7 else now.year - 1


class History:
    def __init__(self, client, db_path: str, settings: dict, leagues: list[str] | None = None):
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.client = client
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self._migrate()
        self.leagues = leagues or [settings.get("espn_league", "esp.1")]
        self.n_seasons = settings.get("history_seasons", 2)
        self.sync_every = settings.get("sync_minutes", 30) * 60
        self._sem = asyncio.Semaphore(4)
        self._snap = None
        self._snap_version = None
        self._lineups: dict = {}          # (league, home_id, away_id, date) -> (fetched_at, lineup or None)
        self._boards: dict = {}           # (league, yyyymmdd) -> (fetched_at, events)

    @property
    def version(self) -> int:
        """Changes whenever new matches are stored (cached models are rebuilt then)."""
        return int(self._meta("data_version", 0))

    def _migrate(self) -> None:
        self.db.execute("CREATE TABLE IF NOT EXISTS hist_meta (key TEXT PRIMARY KEY, value TEXT)")
        if self._meta("schema_version") != SCHEMA_VERSION:
            for t in ("hist_matches", "hist_team", "hist_player", "hist_pending"):
                self.db.execute(f"DROP TABLE IF EXISTS {t}")
            self.db.execute("DELETE FROM hist_meta")
            self.db.executescript(SCHEMA)
            self._set_meta("schema_version", SCHEMA_VERSION)
        self.db.executescript(SCHEMA)

    # ---------------------------------------------------------------- download
    async def _get(self, url: str, params: dict | None = None) -> dict | None:
        async with self._sem:
            r = await self.client.get(url, params=params)
            await asyncio.sleep(0.1)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def _meta(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM hist_meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def _set_meta(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO hist_meta VALUES (?, ?)", (key, str(value)))
        self.db.commit()

    async def season_event_ids(self, league: str, year: int) -> list[int]:
        data = await self._get(CORE.format(league=league, year=year), {"limit": 1000})
        ids = []
        for item in (data or {}).get("items", []):
            m = _EVENT_ID.search(item.get("$ref", ""))
            if m:
                ids.append(int(m.group(1)))
        return ids

    async def summary(self, event_id: int, league: str | None = None) -> dict | None:
        return await self._get(SITE.format(league=league or self.leagues[0]), {"event": event_id})

    async def lineup(self, league: str, home_id: int, away_id: int, kickoff: datetime) -> dict | None:
        """{player_id: starter?} for an upcoming match, None until ESPN publishes the line-ups."""
        day = kickoff.strftime("%Y%m%d")
        key = (league, home_id, away_id, day)
        now = time.time()
        cached = self._lineups.get(key)
        if cached and (cached[1] is not None or now - cached[0] < 600):
            return cached[1]
        result = None
        try:
            board = self._boards.get((league, day))
            if not board or now - board[0] > 3 * 3600:
                data = await self._get(SCOREBOARD.format(league=league), {"dates": day})
                board = (now, (data or {}).get("events") or [])
                self._boards[(league, day)] = board
            for ev in board[1]:
                comp = (ev.get("competitions") or [{}])[0]
                ids = {c.get("homeAway"): _num(c.get("id")) for c in comp.get("competitors") or []}
                if ids.get("home") == home_id and ids.get("away") == away_id:
                    result = parse_lineup(await self.summary(_num(ev["id"]), league))
                    break
        except Exception as exc:
            log.warning("lineup %s %s-%s failed: %r", league, home_id, away_id, exc)
        self._lineups[key] = (now, result)
        return result

    def _todo(self, ids: list[int], now: float) -> list[int]:
        done = {r[0] for r in self.db.execute("SELECT event_id FROM hist_matches")}
        waiting = {r[0]: r[1] for r in self.db.execute("SELECT event_id, ts FROM hist_pending")}
        # ask again for a pending match 3 hours after its kick-off
        return [i for i in ids if i not in done and (i not in waiting or waiting[i] + 3 * 3600 < now)]

    def _store(self, league: str, season: int, event_id: int, info: dict) -> bool:
        cur = self.db.cursor()
        if not info["completed"]:
            cur.execute("INSERT OR REPLACE INTO hist_pending VALUES (?,?,?,?)", (event_id, season, info["ts"], league))
            self.db.commit()
            return False
        cur.execute("DELETE FROM hist_pending WHERE event_id=?", (event_id,))
        ok = len(info["teams"]) == 2
        cur.execute("INSERT OR REPLACE INTO hist_matches VALUES (?,?,?,?,?,?,?,?,?)",
                    (event_id, season, info["ts"], info["home_id"], info["home_name"],
                     info["away_id"], info["away_name"], int(ok), league))
        for team_id, t in info["teams"].items():
            cur.execute("INSERT OR REPLACE INTO hist_team VALUES (?,?,?,?,?,?,?,?,?)",
                        (event_id, team_id, info["ts"], t[SHOTS], t[SHOTS_ON_TARGET], t[CORNERS], t[CARDS],
                         t[FOULS_COMMITTED], t[SAVES]))
        for p in info["players"]:
            cur.execute("INSERT OR REPLACE INTO hist_player VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (event_id, p["player_id"], p["team_id"], info["ts"], p["name"], p["minutes"],
                         p[SHOTS], p[SHOTS_ON_TARGET], p[FOULS_WON], p[FOULS_COMMITTED], None))
        self.db.commit()
        return True

    async def _fetch_and_store(self, league: str, season: int, event_id: int) -> bool:
        try:
            data = await self.summary(event_id, league)
            info = parse_summary(data) if data else None
            return bool(info) and self._store(league, season, event_id, info)
        except Exception as exc:          # retried on the next sync
            log.warning("history: event %s failed: %r", event_id, exc)
            return False

    async def sync(self, force: bool = False) -> int:
        """Download newly finished matches. Returns how many were added."""
        now = time.time()
        if not force and now - float(self._meta("last_sync", 0)) < self.sync_every:
            return 0
        first = current_season()
        added = 0
        for league in self.leagues:
            for year in range(first, first - self.n_seasons, -1):
                if year != first and self._meta(f"season_complete:{league}:{year}") == "1":
                    continue
                try:
                    todo = self._todo(await self.season_event_ids(league, year), now)
                except Exception as exc:
                    log.warning("history: %s %s fixture list failed: %r", league, year, exc)
                    continue
                results = await asyncio.gather(*(self._fetch_and_store(league, year, i) for i in todo))
                added += sum(results)
                pending = self.db.execute("SELECT COUNT(*) FROM hist_pending WHERE season_id=? AND league=?",
                                          (year, league)).fetchone()[0]
                if year != first and all(results) and pending == 0:
                    self._set_meta(f"season_complete:{league}:{year}", 1)
        self._set_meta("last_sync", now)
        if added:
            self._set_meta("data_version", self.version + 1)
            log.info("history: %d new matches stored", added)
        return added

    # ---------------------------------------------------------------- read
    def snapshot(self) -> Snapshot:
        """In-memory copy of the history; reused while no new match has been stored."""
        if self._snap is not None and self._snap_version == self.version:
            return self._snap
        snap = Snapshot()
        marks = ",".join("?" * len(self.leagues))
        for r in self.db.execute("SELECT event_id, ts, home_id, home_name, away_id, away_name, league "
                                 f"FROM hist_matches WHERE COALESCE(league, 'esp.1') IN ({marks}) ORDER BY ts",
                                 self.leagues):
            snap.team_names[r["home_id"]] = r["home_name"]
            snap.team_names[r["away_id"]] = r["away_name"]
            league = r["league"] or "esp.1"
            snap.matches[r["event_id"]] = {"ts": r["ts"], "home_id": r["home_id"], "away_id": r["away_id"],
                                           "league": league}
            snap.team_league[r["home_id"]] = snap.team_league[r["away_id"]] = league
        for r in self.db.execute("SELECT * FROM hist_team ORDER BY ts DESC"):
            row = dict(r)
            m = snap.matches.get(r["event_id"])
            if not m:
                continue                      # a league this bot does not follow
            if m:     # venue, opponent and league, used by the situational model
                row["is_home"] = r["team_id"] == m["home_id"]
                row["opp"] = m["away_id"] if row["is_home"] else m["home_id"]
                row["league"] = m["league"]
            snap.team_series[r["team_id"]].append(row)
            snap.team_match[(r["event_id"], r["team_id"])] = row
        for r in self.db.execute("SELECT * FROM hist_player ORDER BY ts DESC"):
            if r["event_id"] not in snap.matches:
                continue
            row = dict(r)
            snap.player_rows[r["player_id"]].append(row)
            snap.event_players[r["event_id"]].append(row)
            snap.player_names.setdefault(r["player_id"], r["name"])   # newest spelling
            snap.team_players[r["team_id"]].add(r["player_id"])
        self._snap, self._snap_version = snap, self.version
        return snap


    def counts(self) -> dict:
        q = lambda sql: self.db.execute(sql).fetchone()[0]   # noqa: E731
        per_league = {r[0]: r[1] for r in self.db.execute(
            "SELECT league, COUNT(*) FROM hist_matches WHERE ok=1 GROUP BY league")}
        return {"matches": q("SELECT COUNT(*) FROM hist_matches"),
                "with_stats": q("SELECT COUNT(*) FROM hist_matches WHERE ok=1"),
                "player_rows": q("SELECT COUNT(*) FROM hist_player"), "leagues": per_league}
