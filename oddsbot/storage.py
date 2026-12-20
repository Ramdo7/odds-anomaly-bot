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
-- every pick the bot showed (kind "list": EV >= list_min_ev) or pushed (kind "push"),
-- recorded the first time it appeared, settled later with the ESPN result
CREATE TABLE IF NOT EXISTS picks (
    key TEXT PRIMARY KEY, kind TEXT, method TEXT,
    kickoff INTEGER, match TEXT, home_id INTEGER, away_id INTEGER,
    scope TEXT, subject_id INTEGER, team_id INTEGER, subject TEXT, stat TEXT, line REAL,
    p REAL, odds REAL, source TEXT, ev REAL, first_seen INTEGER,
    last_odds REAL, last_seen INTEGER,
    result INTEGER, actual INTEGER, settled_at INTEGER
);
"""


# /balance groups picks by estimated odds, to see where the model really wins
EST_BANDS = [("est≤1,60", 1.60), ("est 1,60-2,00", 2.00), ("est 2,00-3,00", 3.00), ("est >3,00", 1e9)]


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

    # ------------------------------------------------------------ pick tracking
    def track_picks(self, picks, kind: str) -> int:
        """Record picks the first time they appear (one per team/player and market).
        Later cycles only update the latest price of that same line. Returns new rows."""
        now, added = int(time.time()), 0
        for pk in picks:
            key = f"{kind}|{pk.market_key()}"
            cur = self.db.execute(
                """INSERT OR IGNORE INTO picks (key, kind, method, kickoff, match, home_id, away_id, scope,
                       subject_id, team_id, subject, stat, line, p, odds, source, ev, first_seen,
                       last_odds, last_seen)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (key, kind, pk.method, int(pk.start.timestamp()), f"{pk.home} - {pk.away}", pk.home_id,
                 pk.away_id, pk.scope, pk.subject_id, pk.team_id, pk.subject, pk.stat, pk.line, pk.p,
                 pk.best_odds, pk.best_source, pk.ev, now, pk.best_odds, now))
            if cur.rowcount:
                added += 1
            else:
                self.db.execute("UPDATE picks SET last_odds=?, last_seen=? WHERE key=? AND line=? AND kickoff>?",
                                (pk.best_odds, now, key, pk.line, now))
        self.db.commit()
        return added

    def unsettled(self, before: float) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM picks WHERE result IS NULL AND kickoff < ?",
                               (int(before),)).fetchall()

    def settle(self, key: str, result: int, actual: int | None) -> None:
        """result: 1 won, 0 lost, -1 void (player did not play)."""
        self.db.execute("UPDATE picks SET result=?, actual=?, settled_at=? WHERE key=?",
                        (result, actual, int(time.time()), key))
        self.db.commit()

    def picks_summary(self, since: float = 0) -> dict:
        """Per kind ('list' / 'push') and scope: settled, won, void, expected hits, profit."""
        out: dict = {}
        for r in self.db.execute("SELECT * FROM picks WHERE first_seen >= ?", (int(since),)):
            est = 1.0 / r["p"] if r["p"] else 99.0
            band = next(b for b, hi in EST_BANDS if est <= hi)
            for k in ((r["kind"], "all"), (r["kind"], r["scope"]), (r["kind"], band)):
                s = out.setdefault(k, {"n": 0, "won": 0, "void": 0, "pending": 0, "p": 0.0, "profit": 0.0,
                                       "first": r["first_seen"]})
                s["first"] = min(s["first"], r["first_seen"])
                if r["result"] is None:
                    s["pending"] += 1
                elif r["result"] < 0:
                    s["void"] += 1
                else:
                    s["n"] += 1
                    s["won"] += r["result"]
                    s["p"] += r["p"]
                    s["profit"] += (r["odds"] - 1) if r["result"] else -1.0
        return out

    def report(self) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM alerts WHERE kickoff < ? ORDER BY kickoff DESC", (int(time.time()),)
        ).fetchall()
