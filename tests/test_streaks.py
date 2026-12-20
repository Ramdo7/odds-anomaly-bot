import asyncio
from datetime import datetime, timedelta, timezone

from oddsbot.history import History, current_season, parse_summary, player_minutes
from oddsbot.models import (CARDS, CORNERS, FOULS_COMMITTED, FOULS_WON, OVER, PLAYER, SAVES, SHOTS, TEAM,
                            Event, Quote)
from oddsbot.names import same_player
from oddsbot.notify import format_streak_alert, format_streak_list
from oddsbot.sources import bwin, paf
from oddsbot.streaks import StreakSettings, compute, count, todays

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


def test_real_sociedad_10_shots_like_the_channel():
    quotes = [q("codere", TEAM, "away", SHOTS, 9.5, 2.40), q("bwin", TEAM, "away", SHOTS, 9.5, 2.30),
              q("paf", TEAM, "away", SHOTS, 9.5, 2.10, home="Barcelona", away="Real Sociedad")]
    picks = compute(quotes, Snap(), StreakSettings(method="streak"), NOW)
    assert len(picks) == 1
    pk = picks[0]
    assert (pk.subject, pk.hits, pk.n, pk.run) == ("Real Sociedad", 17, 20, 4)
    assert abs(pk.est_odds - 24 / 19) < 1e-9                 # 1.26, same as the channel's 1.24-1.27
    assert pk.best_source == "codere" and abs(pk.ev - (2.40 * 19 / 24 - 1)) < 1e-9   # +90 %
    msg = format_streak_alert(pk)
    assert "10+ remates" in msg and "17/20" in msg and "4 seguidos" in msg and "2,40" in msg


def test_player_only_counts_60_minute_matches_and_name_variants():
    quotes = [q("bwin", PLAYER, "Oyarzabal, Mikel", FOULS_WON, 1.5, 1.60),
              q("winamax", PLAYER, "M. Oyarzabal", FOULS_WON, 1.5, 1.55)]
    picks = compute(quotes, Snap(), StreakSettings(method="streak"), NOW)
    assert len(picks) == 1
    pk = picks[0]
    assert (pk.hits, pk.n) == (14, 18) and pk.best_odds == 1.60


def test_rare_events_are_not_streaks():
    # Athletic 26+ shots happened 1/20 (5 %); smoothing would say 12.5 % -> fake EV at 14.00
    quotes = [q("bwin", TEAM, "away", SHOTS, 13.5, 14.0)]        # Real Sociedad 14+: 0/20 in Snap
    assert compute(quotes, Snap(), StreakSettings(method="streak"), NOW) == []
    assert compute(quotes, Snap(), StreakSettings(method="streak", min_hit_rate=0.0, max_odds=15), NOW)   # only the filter removes it


def test_filters_and_daily_list():
    st = StreakSettings(method="streak", min_hit_rate=0.0, best_line_only=False)
    quotes = [q("codere", TEAM, "away", SHOTS, 9.5, 2.40),
              q("codere", TEAM, "home", CORNERS, 3.5, 1.05),        # below min odds
              q("codere", TEAM, "away", SHOTS, 13.5, 3.00)]          # 0/20 -> negative EV
    picks = compute(quotes, Snap(), st, NOW)
    assert {p.line for p in picks} == {9.5, 13.5}
    day = KICKOFF.astimezone().date()
    listed = todays(picks, picks[0].local_date(), st.list_min_ev)
    assert [p.line for p in listed] == [9.5]
    assert todays(picks, day + timedelta(days=5), st.list_min_ev) == []
    msgs = format_streak_list(listed, "Rachas de hoy")
    assert len(msgs) == 1 and "FC Barcelona - Real Sociedad" in msgs[0] and "EV +90%" in msgs[0]
    assert "No hay sucesos" in format_streak_list([], "Rachas")[0]
    long = format_streak_list(listed * 200, "Rachas", max_len=1000)
    assert len(long) > 1 and all(len(m) <= 1100 for m in long)


def test_past_matches_are_ignored():
    late = NOW + timedelta(days=1)
    picks = compute([q("codere", TEAM, "away", SHOTS, 9.5, 2.40)], Snap(), StreakSettings(method="streak"), late)
    assert picks == []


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
def test_goalkeeper_streak_uses_team_saves_and_team_fouls():
    snap = Snap()
    # Remiro (id 9) played 20 matches; Real Sociedad made 3+ saves in 15 of them
    saves = [4, 3, 5, 3, 2] * 4
    snap.team_series[2824] = [{SHOTS: 11, CORNERS: 5, CARDS: 2, FOULS_COMMITTED: f, SAVES: sv, "event_id": i}
                              for i, (f, sv) in enumerate(zip([14, 12, 9, 13, 15] * 4, saves))]
    snap.team_match = {(i, 2824): row for i, row in enumerate(snap.team_series[2824])}
    snap.player_rows[9] = [{"minutes": 90, "event_id": i, "team_id": 2824, SAVES: 1} for i in range(20)]
    snap.player_names[9] = "Álex Remiro"
    snap.team_players[2824] = {3, 9}
    quotes = [q("codere", PLAYER, "Álex Remiro", SAVES, 2.5, 2.10),        # Codere "3+ Paradas del Portero"
              q("paf", TEAM, "away", FOULS_COMMITTED, 11.5, 2.00)]          # 12+ fouls: 16/20
    picks = {p.stat: p for p in compute(quotes, snap, StreakSettings(method="streak"), NOW)}
    gk = picks[SAVES]
    assert (gk.subject, gk.hits, gk.n) == ("Álex Remiro", 16, 20)       # team saves, not ESPN's GK figure
    fouls = picks[FOULS_COMMITTED]
    assert (fouls.hits, fouls.n) == (16, 20)
    assert "3+ paradas" in format_streak_alert(gk)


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
