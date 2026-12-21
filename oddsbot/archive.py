"""Odds archive: every price the bot reads, so finished matches can be replayed with real prices
(python -m oddsbot simular). A new price is stored only when it changes."""
from __future__ import annotations

import sqlite3
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from .streaks import LineInfo

SCHEMA = """
CREATE TABLE IF NOT EXISTS lines (
    id INTEGER PRIMARY KEY, home_id INTEGER, away_id INTEGER, day TEXT, kickoff INTEGER, event_key TEXT,
    home TEXT, away TEXT, scope TEXT, subject_id INTEGER, team_id INTEGER, subject TEXT, stat TEXT,
    line REAL, side TEXT, source TEXT,
    UNIQUE (home_id, away_id, day, scope, subject_id, stat, line, side, source)
);
CREATE TABLE IF NOT EXISTS prices (line_id INTEGER, ts INTEGER, odds REAL);
CREATE INDEX IF NOT EXISTS prices_by_line ON prices (line_id, ts);
"""


class Archive:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._ids: dict = {}
        self._last: dict = {}

    def _line_id(self, gk: tuple, side: str, source: str, li: LineInfo) -> int:
        key = (*gk, side, source)
        if key in self._ids:
            return self._ids[key]
        home_id, away_id, day, scope, sid, stat, line = gk
        args = (home_id, away_id, day.isoformat(), scope, sid, stat, line, side, source)
        row = self.db.execute("SELECT id FROM lines WHERE home_id=? AND away_id=? AND day=? AND scope=? AND "
                              "subject_id=? AND stat=? AND line=? AND side=? AND source=?", args).fetchone()
        if row:
            line_id = row[0]
            last = self.db.execute("SELECT odds FROM prices WHERE line_id=? ORDER BY ts DESC LIMIT 1",
                                   (line_id,)).fetchone()
            if last:
                self._last[line_id] = last[0]
        else:
            line_id = self.db.execute(
                "INSERT INTO lines (home_id, away_id, day, kickoff, event_key, home, away, scope, subject_id, "
                "team_id, subject, stat, line, side, source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (home_id, away_id, day.isoformat(), int(li.start.timestamp()), li.event_key, li.home, li.away,
                 scope, sid, li.team_id, li.subject, stat, line, side, source)).lastrowid
        self._ids[key] = line_id
        return line_id

    def record(self, overs: dict, unders: dict, info: dict, now: float | None = None) -> int:
        """Store the prices of one cycle (output of streaks.gather). Returns how many changed."""
        now = int(now or time.time())
        changed = 0
        for side, book in (("over", overs), ("under", unders)):
            for gk, by_source in book.items():
                li = info.get(gk)
                if li is None:
                    continue
                for source, odds in by_source.items():
                    line_id = self._line_id(gk, side, source, li)
                    if self._last.get(line_id) != odds:
                        self.db.execute("INSERT INTO prices VALUES (?,?,?)", (line_id, now, odds))
                        self._last[line_id] = odds
                        changed += 1
        self.db.commit()
        return changed

    # ------------------------------------------------------------ replay
    def matches(self) -> list[tuple]:
        """[(home_id, away_id, day, kickoff)] of every archived match, oldest first."""
        return [(r[0], r[1], date.fromisoformat(r[2]), r[3]) for r in self.db.execute(
            "SELECT home_id, away_id, day, MIN(kickoff) FROM lines GROUP BY home_id, away_id, day ORDER BY 4")]

    def lines_at(self, home_id: int, away_id: int, day: date, moment: str | float):
        """Prices of one match as they were at a moment: "primera" (first price seen),
        "cierre" (last price before kick-off) or a number of hours before kick-off.
        Returns (overs, unders, info) like streaks.gather."""
        overs: dict = defaultdict(dict)
        unders: dict = defaultdict(dict)
        info: dict = {}
        for r in self.db.execute("SELECT * FROM lines WHERE home_id=? AND away_id=? AND day=?",
                                 (home_id, away_id, day.isoformat())).fetchall():
            if moment == "primera":
                price = self.db.execute("SELECT odds FROM prices WHERE line_id=? ORDER BY ts LIMIT 1",
                                        (r["id"],)).fetchone()
            else:
                until = r["kickoff"] if moment == "cierre" else r["kickoff"] - float(moment) * 3600
                price = self.db.execute("SELECT odds FROM prices WHERE line_id=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                                        (r["id"], until)).fetchone()
            if not price:
                continue
            gk = (home_id, away_id, day, r["scope"], r["subject_id"], r["stat"], r["line"])
            (overs if r["side"] == "over" else unders)[gk][r["source"]] = price[0]
            info.setdefault(gk, LineInfo(r["event_key"], datetime.fromtimestamp(r["kickoff"], timezone.utc),
                                         r["home"], r["away"], r["subject"], r["team_id"]))
        return overs, unders, info

    def size(self) -> dict:
        q = lambda sql: self.db.execute(sql).fetchone()[0]   # noqa: E731
        return {"matches": q("SELECT COUNT(DISTINCT home_id || '-' || away_id || day) FROM lines"),
                "lines": q("SELECT COUNT(*) FROM lines"), "prices": q("SELECT COUNT(*) FROM prices")}
