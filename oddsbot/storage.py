"""SQLite: alert history, de-duplication and closing-line tracking (CLV)."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    key          TEXT PRIMARY KEY,
    event_key    TEXT, kickoff INTEGER, match TEXT,
    source       TEXT, stat TEXT, scope TEXT, subject TEXT, line REAL, side TEXT,
    level        TEXT,
    odds         REAL, fair_p REAL, ev REAL,
    first_seen   INTEGER, last_sent INTEGER,
    close_odds   REAL, close_fair_p REAL, close_seen INTEGER
);
CREATE TABLE IF NOT EXISTS streak_sent (
    key TEXT PRIMARY KEY, odds REAL, ev REAL, sent_at INTEGER
);
"""


class Store:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def should_send(self, alert, resend_hours: float = 12, min_odds_rise: float = 0.05) -> bool:
        row = self.db.execute("SELECT * FROM alerts WHERE key=?", (alert.key(),)).fetchone()
        if row is None:
            return True
        if alert.level == "error" and row["level"] != "error":
            return True
        if alert.quote.odds >= row["odds"] * (1 + min_odds_rise):
            return True
        return time.time() - row["last_sent"] > resend_hours * 3600

    def record_sent(self, alert) -> None:
        q, now = alert.quote, int(time.time())
        self.db.execute(
            """INSERT INTO alerts (key, event_key, kickoff, match, source, stat, scope, subject,
                   line, side, level, odds, fair_p, ev, first_seen, last_sent)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET level=excluded.level, odds=excluded.odds,
                   fair_p=excluded.fair_p, ev=excluded.ev, last_sent=excluded.last_sent""",
            (alert.key(), q.event.key, int(q.event.start.timestamp()),
             f"{q.event.home} - {q.event.away}", q.source, q.stat, q.scope, q.subject, q.line,
             q.side, alert.level, q.odds, alert.fair_p, alert.ev, now, now))
        self.db.commit()

    def update_closing(self, quotes_by_key: dict, fair_by_key: dict) -> None:
        """Keep the last pre-kickoff price of every alerted selection (closing line)."""
        now = int(time.time())
        rows = self.db.execute("SELECT key FROM alerts WHERE kickoff > ?", (now,)).fetchall()
        for r in rows:
            k = r["key"]
            if k in quotes_by_key:
                self.db.execute(
                    "UPDATE alerts SET close_odds=?, close_fair_p=?, close_seen=? WHERE key=?",
                    (quotes_by_key[k], fair_by_key.get(k), now, k))
        self.db.commit()

    def should_send_streak(self, pick, min_odds_rise: float = 0.05) -> bool:
        """Each streak pick is pushed once, again only if its best price improves."""
        row = self.db.execute("SELECT odds FROM streak_sent WHERE key=?", (pick.key(),)).fetchone()
        return row is None or pick.best_odds >= row["odds"] * (1 + min_odds_rise)

    def record_streak(self, pick) -> None:
        self.db.execute("INSERT OR REPLACE INTO streak_sent VALUES (?,?,?,?)",
                        (pick.key(), pick.best_odds, pick.ev, int(time.time())))
        self.db.commit()

    def report(self) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM alerts WHERE kickoff < ? ORDER BY kickoff DESC", (int(time.time()),)
        ).fetchall()
