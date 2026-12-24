"""SQLite: every pick the bot recommends, its result and the euros won or lost."""
from __future__ import annotations

import sqlite3
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

MADRID = ZoneInfo("Europe/Madrid")

SCHEMA = """
-- kind "list": every recommended pick (model pick or out-of-market price), recorded the first
-- time it appears; kind "push": the ones sent to Telegram (they carry the "Apostado" button).
-- After the match the ESPN result settles them: result 1 won, 0 lost, -1 void.
CREATE TABLE IF NOT EXISTS picks (
    key TEXT PRIMARY KEY, kind TEXT, method TEXT,
    kickoff INTEGER, match TEXT, home_id INTEGER, away_id INTEGER,
    scope TEXT, subject_id INTEGER, team_id INTEGER, subject TEXT, stat TEXT, line REAL,
    p REAL, odds REAL, source TEXT, ev REAL, stake REAL, first_seen INTEGER,
    mkey TEXT, close_odds REAL, close_seen INTEGER, league TEXT,
    bet INTEGER, bet_at INTEGER, lineup_warned INTEGER,
    result INTEGER, actual INTEGER, settled_at INTEGER,
    benched INTEGER        -- 1: the line-up came out and the player is not in the starting XI
);
CREATE TABLE IF NOT EXISTS pushed (key TEXT PRIMARY KEY, odds REAL, sent_at INTEGER);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def profit(row) -> float:
    """Euros won (+) or lost (-) by a settled pick; void = 0."""
    if row["result"] == 1:
        return row["stake"] * (row["odds"] - 1)
    if row["result"] == 0:
        return -row["stake"]
    return 0.0


class Store:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(picks)")}
        if "benched" not in cols:                 # databases from before this column
            self.db.execute("ALTER TABLE picks ADD COLUMN benched INTEGER")
            self.db.commit()

    # ------------------------------------------------------------ meta
    def get_meta(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(value)))
        self.db.commit()

    # ------------------------------------------------------------ Telegram de-duplication
    def should_push(self, pk, min_odds_rise: float = 0.05) -> bool:
        """Push a pick once; again only if its price improves by 5 %+."""
        row = self.db.execute("SELECT odds FROM pushed WHERE key=?", (pk.market_key(),)).fetchone()
        return row is None or pk.best_odds >= row["odds"] * (1 + min_odds_rise)

    def record_push(self, pk) -> None:
        self.db.execute("INSERT OR REPLACE INTO pushed VALUES (?,?,?)",
                        (pk.market_key(), pk.best_odds, int(time.time())))
        self.db.commit()

    # ------------------------------------------------------------ tracking
    def track_picks(self, picks, kind: str) -> int:
        """Record picks the first time they appear (one per team/player and market).
        Returns how many are new."""
        now, added = int(time.time()), 0
        for pk in picks:
            cur = self.db.execute(
                """INSERT OR IGNORE INTO picks (key, kind, method, kickoff, match, home_id, away_id, scope,
                       subject_id, team_id, subject, stat, line, p, odds, source, ev, stake, first_seen,
                       mkey, close_odds, close_seen, league)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (f"{kind}|{pk.market_key()}", kind, pk.method, int(pk.start.timestamp()), f"{pk.home} - {pk.away}",
                 pk.home_id, pk.away_id, pk.scope, pk.subject_id, pk.team_id, pk.subject, pk.stat, pk.line,
                 pk.p, pk.best_odds, pk.best_source, pk.ev, pk.stake, now, pk.key(), pk.best_odds, now,
                 pk.league))
            added += cur.rowcount
        self.db.commit()
        return added

    def mark_benched(self, picks) -> int:
        """Player picks whose player is not in the starting XI: out of "everything the bot
        recommended" (unless you bet them: those stay in your balance)."""
        n = 0
        for pk in picks:
            mk = pk.market_key()
            n += self.db.execute("UPDATE picks SET benched=1 WHERE key IN (?, ?) AND benched IS NULL",
                                 (f"list|{mk}", f"push|{mk}")).rowcount
        self.db.commit()
        return n

    def pick_id(self, kind: str, pk) -> int | None:
        row = self.db.execute("SELECT rowid FROM picks WHERE key=?", (f"{kind}|{pk.market_key()}",)).fetchone()
        return row[0] if row else None

    def update_pick_closing(self, prices: dict, now: float | None = None) -> int:
        """Latest best price of every tracked line until kick-off (the closing price)."""
        now = int(now or time.time())
        n = 0
        for r in self.db.execute("SELECT rowid, mkey FROM picks WHERE kickoff > ? AND mkey IS NOT NULL",
                                 (now,)).fetchall():
            price = prices.get(r["mkey"])
            if price:
                self.db.execute("UPDATE picks SET close_odds=?, close_seen=? WHERE rowid=?", (price, now, r[0]))
                n += 1
        self.db.commit()
        return n

    def mark_bet(self, rowid: int, bet: bool) -> sqlite3.Row | None:
        self.db.execute("UPDATE picks SET bet=?, bet_at=? WHERE rowid=?",
                        (1 if bet else None, int(time.time()) if bet else None, rowid))
        self.db.commit()
        return self.db.execute("SELECT rowid, * FROM picks WHERE rowid=?", (rowid,)).fetchone()

    def is_bet(self, rowid: int | None) -> bool:
        if rowid is None:
            return False
        row = self.db.execute("SELECT bet FROM picks WHERE rowid=?", (rowid,)).fetchone()
        return bool(row and row["bet"])

    def pushed_player_picks(self, start: float, end: float) -> list[sqlite3.Row]:
        """Pushed player picks kicking off in [start, end] not yet checked against the line-up."""
        return self.db.execute(
            "SELECT rowid, * FROM picks WHERE kind='push' AND scope='player' AND lineup_warned IS NULL "
            "AND kickoff BETWEEN ? AND ?", (int(start), int(end))).fetchall()

    def set_lineup_checked(self, rowid: int, status: int) -> None:
        self.db.execute("UPDATE picks SET lineup_warned=? WHERE rowid=?", (status, rowid))
        self.db.commit()

    def unsettled(self, before: float) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM picks WHERE result IS NULL AND kickoff < ?",
                               (int(before),)).fetchall()

    def settle(self, key: str, result: int, actual: int | None) -> None:
        self.db.execute("UPDATE picks SET result=?, actual=?, settled_at=? WHERE key=?",
                        (result, actual, int(time.time()), key))
        self.db.commit()

    # ------------------------------------------------------------ euros
    def rows(self, mine: bool) -> list[sqlite3.Row]:
        """mine=True: what you bet (button); False: everything the bot recommended."""
        sql = ("SELECT * FROM picks WHERE bet=1" if mine else
               "SELECT * FROM picks WHERE kind='list' AND (COALESCE(benched, 0)=0 OR bet=1)")
        return self.db.execute(sql + " ORDER BY kickoff").fetchall()

    def daily(self, mine: bool) -> dict:
        """{date: {"profit", "won", "lost", "void", "staked"}} of settled picks, by Madrid date of the match;
        plus "pending": {"n", "staked"}."""
        days: dict = defaultdict(lambda: {"profit": 0.0, "won": 0, "lost": 0, "void": 0, "staked": 0.0})
        pending = {"n": 0, "staked": 0.0}
        for r in self.rows(mine):
            if r["result"] is None:
                pending["n"] += 1
                pending["staked"] += r["stake"] or 0
                continue
            d = days[datetime.fromtimestamp(r["kickoff"], MADRID).date()]
            d["profit"] += profit(r)
            if r["result"] == 1:
                d["won"] += 1
            elif r["result"] == 0:
                d["lost"] += 1
            else:
                d["void"] += 1
            if r["result"] in (0, 1):
                d["staked"] += r["stake"]
        return {"days": dict(sorted(days.items())), "pending": pending}

    def clv(self, mine: bool, now: float | None = None, max_gap_h: float = 3.0) -> dict:
        """Closing line value of the picks whose match has started: the price you got vs the
        best price just before kick-off (only lines still priced in the last `max_gap_h` hours).
        {"n", "beat" (closed lower: you got a better price), "same", "worse", "avg" (mean of
        odds / closing odds - 1), "by_method": {method: {"n", "beat", "avg"}}}"""
        now = now or time.time()
        out = {"n": 0, "beat": 0, "same": 0, "worse": 0, "avg": 0.0, "by_method": {}}
        total = 0.0
        for r in self.rows(mine):
            if r["kickoff"] > now or not r["close_odds"] or not r["odds"] or r["close_seen"] is None \
                    or r["close_seen"] < r["kickoff"] - max_gap_h * 3600:
                continue
            edge = r["odds"] / r["close_odds"] - 1
            out["n"] += 1
            total += edge
            key = "beat" if edge > 0.005 else "worse" if edge < -0.005 else "same"
            out[key] += 1
            m = out["by_method"].setdefault(r["method"] or "model", {"n": 0, "beat": 0, "sum": 0.0})
            m["n"] += 1
            m["beat"] += key == "beat"
            m["sum"] += edge
        out["avg"] = total / out["n"] if out["n"] else 0.0
        for m in out["by_method"].values():
            m["avg"] = m.pop("sum") / m["n"]
        return out

    def settled_on(self, day, mine: bool) -> list[sqlite3.Row]:
        """Settled picks of one Madrid date."""
        return [r for r in self.rows(mine) if r["result"] is not None
                and datetime.fromtimestamp(r["kickoff"], MADRID).date() == day]
