"""LaLiga match history from SofaScore, cached in SQLite.

Only finished matches are stored, each one downloaded once. The first sync backfills the
current and previous season (~550 matches, a few minutes); later syncs only fetch the
matches played since.

Team stats  : shots, shots on target, corners, cards (yellow + red)
Player stats: minutes, shots, shots on target, fouls won, fouls committed, tackles
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .models import CARDS, CORNERS, FOULS_COMMITTED, FOULS_WON, SHOTS, SHOTS_ON_TARGET, TACKLES

log = logging.getLogger(__name__)

API = "https://www.sofascore.com/api/v1"

TEAM_KEYS = {              # SofaScore statistics key -> our stat
    "totalShotsOnGoal": SHOTS,       # despite the name, this is total shots
    "shotsOnGoal": SHOTS_ON_TARGET,
    "cornerKicks": CORNERS,
}
PLAYER_KEYS = {
    "totalShots": SHOTS,
    "onTargetScoringAttempt": SHOTS_ON_TARGET,
    "wasFouled": FOULS_WON,
    "fouls": FOULS_COMMITTED,
    "totalTackle": TACKLES,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS hist_matches (
    event_id INTEGER PRIMARY KEY, season_id INTEGER, ts INTEGER,
    home_id INTEGER, home_name TEXT, away_id INTEGER, away_name TEXT, ok INTEGER
);
CREATE TABLE IF NOT EXISTS hist_team (
    event_id INTEGER, team_id INTEGER, ts INTEGER,
    shots INTEGER, shots_on_target INTEGER, corners INTEGER, cards INTEGER,
    PRIMARY KEY (event_id, team_id)
);
CREATE TABLE IF NOT EXISTS hist_player (
    event_id INTEGER, player_id INTEGER, team_id INTEGER, ts INTEGER, name TEXT, minutes INTEGER,
    shots INTEGER, shots_on_target INTEGER, fouls_won INTEGER, fouls_committed INTEGER, tackles INTEGER,
    PRIMARY KEY (event_id, player_id)
);
CREATE TABLE IF NOT EXISTS hist_meta (key TEXT PRIMARY KEY, value TEXT);
"""


def parse_team_stats(stats: dict) -> tuple[dict, dict] | None:
    """Return (home, away) dicts of our team stats, or None if the match has no stats."""
    periods = stats.get("statistics") or []
    full = next((p for p in periods if p.get("period") == "ALL"), None)
    if not full:
        return None
    home, away = {}, {}
    yellow, red = [0, 0], [0, 0]
    for group in full.get("groups", []):
        for item in group.get("statisticsItems", []):
            key = item.get("key")
            hv, av = item.get("homeValue"), item.get("awayValue")
            if key in TEAM_KEYS and hv is not None and av is not None:
                home[TEAM_KEYS[key]], away[TEAM_KEYS[key]] = int(hv), int(av)
            elif key == "yellowCards" and hv is not None:
                yellow = [int(hv), int(av or 0)]
            elif key == "redCards" and hv is not None:
                red = [int(hv), int(av or 0)]
    if SHOTS not in home:
        return None
    # a missing card item means none were shown
    home[CARDS], away[CARDS] = yellow[0] + red[0], yellow[1] + red[1]
    return home, away


def parse_lineups(lineups: dict, home_id: int, away_id: int) -> list[dict]:
    """Players who actually played, with our stats (missing counters mean zero)."""
    rows = []
    for side, team_id in (("home", home_id), ("away", away_id)):
        for p in (lineups.get(side) or {}).get("players", []):
            st = p.get("statistics") or {}
            minutes = st.get("minutesPlayed")
            if not minutes:
                continue
            row = {"player_id": p["player"]["id"], "name": p["player"].get("name", ""),
                   "team_id": team_id, "minutes": int(minutes)}
            for key, stat in PLAYER_KEYS.items():
                row[stat] = int(st.get(key) or 0)
            if "totalShots" not in st:   # older matches: rebuild from the parts
                row[SHOTS] = sum(int(st.get(k) or 0) for k in
                                 ("onTargetScoringAttempt", "shotOffTarget", "blockedScoringAttempt"))
            rows.append(row)
    return rows


@dataclass
class Snapshot:
    """Everything the streak calculator needs, loaded in memory once per cycle."""
    team_names: dict = field(default_factory=dict)                       # team_id -> name
    team_series: dict = field(default_factory=lambda: defaultdict(list))  # team_id -> [row] newest first
    player_rows: dict = field(default_factory=lambda: defaultdict(list))  # player_id -> [row] newest first
    player_names: dict = field(default_factory=dict)                     # player_id -> name
    team_players: dict = field(default_factory=lambda: defaultdict(set))  # team_id -> {player_id}


class History:
    def __init__(self, client, db_path: str, settings: dict):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.client = client
        self.db = sqlite3.connect(db_path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.tournament = settings.get("sofascore_tournament", 8)
        self.n_seasons = settings.get("history_seasons", 2)
        self.sync_every = settings.get("sync_minutes", 30) * 60
        self._sem = asyncio.Semaphore(3)

    # ---------------------------------------------------------------- download
    async def _get(self, path: str) -> dict | None:
        async with self._sem:
            r = await self.client.get(API + path, headers={"Referer": "https://www.sofascore.com/"})
            await asyncio.sleep(0.15)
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

    def known_events(self) -> set:
        return {r[0] for r in self.db.execute("SELECT event_id FROM hist_matches")}

    async def finished_events(self, season_id: int, stop_at_known: bool) -> list[dict]:
        """Finished league matches of a season, newest pages first."""
        known, out, page = self.known_events(), [], 0
        while True:
            data = await self._get(f"/unique-tournament/{self.tournament}/season/{season_id}/events/last/{page}")
            if not data:
                break
            events = [e for e in data.get("events", [])
                      if (e.get("status") or {}).get("type") == "finished"]
            new = [e for e in events if e["id"] not in known]
            out.extend(new)
            if not data.get("hasNextPage") or (stop_at_known and events and not new):
                break
            page += 1
        return out

    async def _store_event(self, season_id: int, e: dict) -> bool:
        home_id, away_id = e["homeTeam"]["id"], e["awayTeam"]["id"]
        stats = await self._get(f"/event/{e['id']}/statistics")
        lineups = await self._get(f"/event/{e['id']}/lineups")
        teams = parse_team_stats(stats) if stats else None
        players = parse_lineups(lineups, home_id, away_id) if lineups else []
        ts = e.get("startTimestamp", 0)
        cur = self.db.cursor()
        cur.execute("INSERT OR REPLACE INTO hist_matches VALUES (?,?,?,?,?,?,?,?)",
                    (e["id"], season_id, ts, home_id, e["homeTeam"]["name"], away_id,
                     e["awayTeam"]["name"], int(teams is not None)))
        if teams:
            for team_id, t in ((home_id, teams[0]), (away_id, teams[1])):
                cur.execute("INSERT OR REPLACE INTO hist_team VALUES (?,?,?,?,?,?,?)",
                            (e["id"], team_id, ts, t.get(SHOTS), t.get(SHOTS_ON_TARGET),
                             t.get(CORNERS), t.get(CARDS)))
        for p in players:
            cur.execute("INSERT OR REPLACE INTO hist_player VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (e["id"], p["player_id"], p["team_id"], ts, p["name"], p["minutes"],
                         p[SHOTS], p[SHOTS_ON_TARGET], p[FOULS_WON], p[FOULS_COMMITTED], p[TACKLES]))
        self.db.commit()
        return teams is not None

    async def sync(self, force: bool = False) -> int:
        """Download new finished matches. Returns how many were added."""
        last = float(self._meta("last_sync", 0))
        if not force and time.time() - last < self.sync_every:
            return 0
        seasons = (await self._get(f"/unique-tournament/{self.tournament}/seasons") or {}).get("seasons", [])
        added = 0
        for i, season in enumerate(seasons[:self.n_seasons]):
            sid = season["id"]
            complete = self._meta(f"season_complete:{sid}") == "1"
            if i > 0 and complete:
                continue                    # past season already fully downloaded
            events = await self.finished_events(sid, stop_at_known=(i == 0))
            for e in events:
                try:
                    await self._store_event(sid, e)
                    added += 1
                except Exception as exc:     # keep going; it will be retried next sync
                    log.warning("history: event %s failed: %r", e.get("id"), exc)
            if i > 0:
                self._set_meta(f"season_complete:{sid}", 1)
        self._set_meta("last_sync", time.time())
        if added:
            log.info("history: %d new matches stored", added)
        return added

    # ---------------------------------------------------------------- read
    def snapshot(self) -> Snapshot:
        snap = Snapshot()
        for r in self.db.execute("SELECT home_id, home_name, away_id, away_name FROM hist_matches ORDER BY ts"):
            snap.team_names[r["home_id"]] = r["home_name"]
            snap.team_names[r["away_id"]] = r["away_name"]
        for r in self.db.execute("SELECT * FROM hist_team ORDER BY ts DESC"):
            snap.team_series[r["team_id"]].append(dict(r))
        for r in self.db.execute("SELECT * FROM hist_player ORDER BY ts DESC"):
            snap.player_rows[r["player_id"]].append(dict(r))
            snap.player_names.setdefault(r["player_id"], r["name"])   # newest spelling
            snap.team_players[r["team_id"]].add(r["player_id"])
        return snap

    def counts(self) -> dict:
        q = lambda sql: self.db.execute(sql).fetchone()[0]   # noqa: E731
        return {"matches": q("SELECT COUNT(*) FROM hist_matches"),
                "with_stats": q("SELECT COUNT(*) FROM hist_matches WHERE ok=1"),
                "player_rows": q("SELECT COUNT(*) FROM hist_player")}
