import asyncio
from datetime import datetime, timezone

from oddsbot.history import History, current_season, parse_summary, player_minutes
from oddsbot.models import (CARDS, CORNERS, FOULS_COMMITTED, FOULS_WON, OVER, PLAYER, SAVES, SHOTS, TEAM,
                            Event, Quote)
from oddsbot.names import same_player
from oddsbot.sources import bwin, paf
from oddsbot.streaks import count

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
KICKOFF = datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc)   # 21:00 Madrid

# ---------------------------------------------------------------- ESPN parsing
def summary(event_id=401882762, completed=True, date="2026-12-19T20:00Z"):
    """Trimmed ESPN summary, same shape as the real Barcelona - Real Sociedad (19/12/2026)."""
    def stats(shots, sot, corners, yellow, red, fouls=0, saves=0):
        return [{"name": "foulsCommitted", "displayValue": str(fouls)}, {"name": "saves", "displayValue": str(saves)},
                {"name": "totalShots", "displayValue": str(shots)}, {"name": "shotsOnTarget", "displayValue": str(sot)},
                {"name": "wonCorners", "displayValue": str(corners)}, {"name": "yellowCards", "displayValue": str(yellow)},
                {"name": "redCards", "displayValue": str(red)}, {"name": "possessionPct", "displayValue": "61.3"}]

    def player(pid, name, starter, sub_in=False, sub_out=False, minutes=(), **st):
        return {"athlete": {"id": str(pid), "displayName": name}, "starter": starter, "subbedIn": sub_in,
                "subbedOut": sub_out, "plays": [{"substitution": True, "clock": {"displayValue": m}} for m in minutes],
                "stats": [{"name": k, "value": v} for k, v in st.items()]}

    return {
        "header": {"competitions": [{"date": date, "status": {"type": {"completed": completed}}, "competitors": [
            {"homeAway": "home", "id": "83", "team": {"displayName": "Barcelona"}},
            {"homeAway": "away", "id": "89", "team": {"displayName": "Real Sociedad"}}]}]},
        "boxscore": {"teams": [{"team": {"id": "83"}, "statistics": stats(20, 7, 6, 0, 1, fouls=8, saves=4)},
                               {"team": {"id": "89"}, "statistics": stats(11, 4, 4, 1, 0, fouls=12, saves=4)}]} if completed else {},
        "rosters": [] if not completed else [
            {"team": {"id": "83"}, "roster": [
                player(1, "Jules Koundé", True, foulsCommitted=2, totalShots=0, shotsOnTarget=0, foulsSuffered=0),
                player(2, "Unused Sub", False)]},
            {"team": {"id": "89"}, "roster": [
                player(3, "Mikel Oyarzabal", True, sub_out=True, minutes=["64'"], foulsSuffered=3, totalShots=3,
                       shotsOnTarget=1, foulsCommitted=0),
                player(4, "Orri Óskarsson", False, sub_in=True, minutes=["56'"], totalShots=1)]}]}


def test_parse_summary_and_minutes():
    info = parse_summary(summary())
    assert info["completed"] and (info["home_id"], info["away_id"]) == (83, 89)
    assert info["teams"][83] == {SHOTS: 20, "shots_on_target": 7, CORNERS: 6, CARDS: 1,
                                 FOULS_COMMITTED: 8, SAVES: 4}
    assert info["teams"][89][CARDS] == 1
    by_name = {p["name"]: p for p in info["players"]}
    assert "Unused Sub" not in by_name                         # did not play
    assert by_name["Jules Koundé"]["minutes"] == 90
    assert by_name["Mikel Oyarzabal"]["minutes"] == 64 and by_name["Mikel Oyarzabal"][FOULS_WON] == 3
    assert by_name["Orri Óskarsson"]["minutes"] == 34 and by_name["Orri Óskarsson"]["team_id"] == 89
    future = parse_summary(summary(completed=False, date="2027-05-01T19:00Z"))
    assert future["completed"] is False and future["teams"] == {}


def test_player_minutes_edge_cases():
    sub = {"starter": False, "subbedIn": True, "subbedOut": True,
           "plays": [{"substitution": True, "clock": {"displayValue": "46'"}},
                     {"substitution": True, "clock": {"displayValue": "90'+3'"}}]}
    assert player_minutes(sub) == 44
    assert player_minutes({"starter": False, "subbedIn": False}) == 0


class FakeResp:
    def __init__(self, data, code=200):
        self._d, self.status_code = data, code

    def json(self):
        return self._d

    def raise_for_status(self):
        pass


class FakeESPN:
    """Current season: one finished match and one in the future. Previous season: one match."""

    def __init__(self):
        self.calls = []

    async def get(self, url, params=None, **kw):
        if "/seasons/" in url:
            year = int(url.split("/seasons/")[1].split("/")[0])
            ids = [101, 102] if year == current_season() else [201]
            return FakeResp({"items": [{"$ref": f"http://x/events/{i}?lang=en"} for i in ids]})
        event = params["event"]
        self.calls.append(event)
        if event == 102:
            return FakeResp(summary(102, completed=False, date="2099-01-01T20:00Z"))
        return FakeResp(summary(event))


def test_history_sync_is_incremental(tmp_path):
    client = FakeESPN()
    h = History(client, str(tmp_path / "h.sqlite"), {"sync_minutes": 0})
    assert asyncio.run(h.sync(force=True)) == 2               # 101 and 201; 102 not played yet
    assert h.counts() == {"matches": 2, "with_stats": 2, "player_rows": 6, "leagues": {"esp.1": 2}}
    client.calls.clear()
    assert asyncio.run(h.sync(force=True)) == 0
    assert client.calls == []          # nothing re-downloaded: 102 waits for kick-off, 201's season is complete
    snap = h.snapshot()
    assert snap.team_names[89] == "Real Sociedad"
    assert len(snap.team_series[89]) == 2 and 3 in snap.team_players[89]


# ---------------------------------------------------------------- streak maths
def test_count_hits_and_run():
    assert count([11, 12, 9, 15], 10) == (3, 2)
    assert count([5, 12], 10) == (1, 0)


class Snap:
    """Hand-built Snapshot: Real Sociedad shot 10+ in 17 of its last 20 matches."""

    def __init__(self):
        rs = [12, 11, 14, 10, 8] + [11] * 12 + [7, 9, 10]          # newest first: 17/20, 4 in a row
        self.team_names = {2817: "FC Barcelona", 2824: "Real Sociedad"}
        self.team_series = {2824: [{SHOTS: v, CORNERS: 5, CARDS: 2} for v in rs],
                            2817: [{SHOTS: 15, CORNERS: 7, CARDS: 1}] * 20}
        # Oyarzabal: fouls won in 60+ min matches; 3 short appearances must be ignored
        oy = [{"minutes": 90, FOULS_WON: 2}] * 14 + [{"minutes": 20, FOULS_WON: 0}] * 3 + \
             [{"minutes": 75, FOULS_WON: 0}] * 4
        self.player_rows = {3: oy}
        self.player_names = {3: "Mikel Oyarzabal"}
        self.team_players = {2824: {3}}


def q(source, scope, subject, stat, line, odds, home="FC Barcelona", away="Real Sociedad"):
    ev = Event(source, "1", home, away, KICKOFF, key="sr:1")
    return Quote(source=source, group=source, event=ev, stat=stat, scope=scope, subject=subject,
                 subject_key=subject.lower(), line=line, side=OVER, odds=odds)


# ---------------------------------------------------------------- names and card markets
def test_name_variants():
    assert same_player("López, Unai", "Unai López")
    assert same_player("L. Sučić", "Luka Sučić")
    assert not same_player("L. Sučić", "Pedro Sučić")


def test_card_markets_are_parsed():
    ev = Event("bwin", "2:1", "Rayo Vallecano", "Málaga CF", KICKOFF)
    data = {"fixture": {"optionMarkets": [
        {"name": {"value": "Málaga CF - Total de tarjetas"}, "status": "Visible", "options": [
            {"name": {"value": "Más de 2,5"}, "status": "Visible", "price": {"odds": 1.88}},
            {"name": {"value": "Menos de 2,5"}, "status": "Visible", "price": {"odds": 1.80}}]},
        {"name": {"value": "Número de tarjetas en total"}, "status": "Visible", "options": [
            {"name": {"value": "Más de 4,5"}, "status": "Visible", "price": {"odds": 1.78}}]}]}}
    qs = bwin.parse_fixture(bwin.Bwin(None, {}), ev, data)
    assert {(x.stat, x.scope, x.subject, x.line) for x in qs} == {
        (CARDS, TEAM, "away", 2.5), (CARDS, "match", "match", 4.5)}

    pev = Event("paf", "9", "Rayo Vallecano", "Málaga", KICKOFF)
    offers = {"betOffers": [{"criterion": {"englishLabel": "Total Cards - Rayo Vallecano"}, "outcomes": [
        {"type": "OT_OVER", "line": 2500, "odds": 2450, "status": "OPEN"},
        {"type": "OT_UNDER", "line": 2500, "odds": 1470, "status": "OPEN"}]}]}
    pq = paf.parse_betoffers(paf.Paf(None, {}), pev, offers)
    assert {(x.stat, x.subject, x.side) for x in pq} == {(CARDS, "home", "over"), (CARDS, "home", "under")}


# ---------------------------------------------------------------- saves and team fouls
def test_saves_markets_in_each_bookmaker():
    from oddsbot.sources import codere
    ev = Event("codere", "1", "Deportivo La Coruña", "Real Madrid", KICKOFF)
    games = [{"Name": "3+ Paradas del Portero", "Locked": False,
              "Results": [{"Name": "Germán Parreño Boix", "Odd": 1.1, "Locked": False}]}]
    cq = codere.parse_games(codere.Codere(None, {}), ev, games)
    assert [(x.stat, x.scope, x.line) for x in cq] == [(SAVES, PLAYER, 2.5)]

    pev = Event("paf", "9", "Deportivo A Coruña", "Real Madrid", KICKOFF)
    offers = {"betOffers": [{"criterion": {"englishLabel": "Goalkeeper Saves - Deportivo A Coruña (Settled using Opta data)"},
                             "outcomes": [{"type": "OT_OVER", "line": 4500, "odds": 1600, "status": "OPEN"}]},
                            {"criterion": {"englishLabel": "Goalkeeper Saves (Settled using Opta data)"},
                             "outcomes": [{"type": "OT_OVER", "line": 6500, "odds": 1550, "status": "OPEN"}]}]}
    pq = paf.parse_betoffers(paf.Paf(None, {}), pev, offers)
    assert {(x.stat, x.scope, x.subject, x.line) for x in pq} == {(SAVES, TEAM, "home", 4.5), (SAVES, "match", "match", 6.5)}

    bev = Event("bwin", "2:1", "Espanyol", "Celta de Vigo", KICKOFF)
    data = {"fixture": {"optionMarkets": [{"name": {"value": "Espanyol: Paradas del portero"}, "status": "Visible",
                                           "options": [{"name": {"value": "3+ paradas"}, "status": "Visible", "price": {"odds": 1.5}},
                                                       {"name": {"value": "Más de 4,5"}, "status": "Visible", "price": {"odds": 2.4}}]}]}}
    bq = bwin.parse_fixture(bwin.Bwin(None, {}), bev, data)
    assert {(x.stat, x.subject, x.line) for x in bq} == {(SAVES, "home", 2.5), (SAVES, "home", 4.5)}


def test_old_history_is_rebuilt_once(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.sqlite")
    db = sqlite3.connect(path)       # version-1 file: hist_team without fouls/saves, no schema_version
    db.executescript("CREATE TABLE hist_team (event_id INTEGER, team_id INTEGER, ts INTEGER, shots INTEGER);"
                     "INSERT INTO hist_team VALUES (1, 2, 3, 4);"
                     "CREATE TABLE hist_meta (key TEXT PRIMARY KEY, value TEXT);")
    db.commit(); db.close()
    h = History(None, path, {})
    cols = [r[1] for r in h.db.execute("PRAGMA table_info(hist_team)")]
    assert "saves" in cols and "fouls_committed" in cols
    assert h.db.execute("SELECT COUNT(*) FROM hist_team").fetchone()[0] == 0
    h.db.execute("INSERT INTO hist_meta VALUES ('x', '1')"); h.db.commit()
    h2 = History(None, path, {})                                   # already migrated: kept
    assert h2._meta("x") == "1"
