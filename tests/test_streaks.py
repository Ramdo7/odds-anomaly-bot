import asyncio
from datetime import datetime, timedelta, timezone

from oddsbot.history import History, parse_lineups, parse_team_stats
from oddsbot.models import (CARDS, CORNERS, FOULS_WON, OVER, PLAYER, SHOTS, TEAM, Event, Quote)
from oddsbot.names import same_player
from oddsbot.notify import format_streak_alert, format_streak_list
from oddsbot.sources import bwin, paf
from oddsbot.streaks import StreakSettings, compute, count, todays

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
KICKOFF = datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc)   # 21:00 Madrid

# ---------------------------------------------------------------- SofaScore parsing
STATS = {"statistics": [{"period": "ALL", "groups": [
    {"statisticsItems": [
        {"key": "totalShotsOnGoal", "homeValue": 20, "awayValue": 11},
        {"key": "shotsOnGoal", "homeValue": 7, "awayValue": 4},
        {"key": "cornerKicks", "homeValue": 6, "awayValue": 4},
        {"key": "yellowCards", "homeValue": 0, "awayValue": 1},
        {"key": "redCards", "homeValue": 1, "awayValue": 0}]}]}]}

LINEUPS = {"home": {"players": [
    {"player": {"id": 1, "name": "Jules Koundé"}, "statistics": {
        "minutesPlayed": 90, "totalShots": 0, "onTargetScoringAttempt": 0, "wasFouled": 0,
        "fouls": 2, "totalTackle": 1}},
    {"player": {"id": 2, "name": "Unused Sub"}, "statistics": {}}]},
    "away": {"players": [
        {"player": {"id": 3, "name": "Mikel Oyarzabal"}, "statistics": {
            "minutesPlayed": 64, "onTargetScoringAttempt": 1, "shotOffTarget": 2, "wasFouled": 3}}]}}


def test_parse_team_stats_and_lineups():
    home, away = parse_team_stats(STATS)
    assert (home[SHOTS], away[SHOTS], home[CORNERS], home[CARDS], away[CARDS]) == (20, 11, 6, 1, 1)
    rows = parse_lineups(LINEUPS, 2817, 2824)
    assert [r["player_id"] for r in rows] == [1, 3]            # the unused sub is skipped
    oyarzabal = rows[1]
    assert oyarzabal["team_id"] == 2824 and oyarzabal[FOULS_WON] == 3
    assert oyarzabal[SHOTS] == 3                              # rebuilt from on/off target
    assert parse_team_stats({"statistics": []}) is None


class FakeResp:
    def __init__(self, data, code=200):
        self._d, self.status_code = data, code

    def json(self):
        return self._d

    def raise_for_status(self):
        pass


class FakeSofa:
    """Two seasons with one finished match each."""

    def __init__(self):
        self.calls = []

    async def get(self, url, **kw):
        path = url.split("/api/v1")[1]
        self.calls.append(path)
        if path.endswith("/seasons"):
            return FakeResp({"seasons": [{"id": 2, "name": "LaLiga 26/27"}, {"id": 1, "name": "LaLiga 25/26"}]})
        if "/events/last/" in path:
            sid = int(path.split("/season/")[1].split("/")[0])
            ev = {"id": 100 + sid, "status": {"type": "finished"}, "startTimestamp": 1_700_000_000 + sid,
                  "homeTeam": {"id": 2817, "name": "FC Barcelona"}, "awayTeam": {"id": 2824, "name": "Real Sociedad"}}
            return FakeResp({"events": [ev, {**ev, "id": 999, "status": {"type": "notstarted"}}],
                             "hasNextPage": False})
        if path.endswith("/statistics"):
            return FakeResp(STATS)
        if path.endswith("/lineups"):
            return FakeResp(LINEUPS)
        return FakeResp(None, 404)


def test_history_sync_is_incremental(tmp_path):
    client = FakeSofa()
    h = History(client, str(tmp_path / "h.sqlite"), {"sync_minutes": 0})
    assert asyncio.run(h.sync(force=True)) == 2
    assert h.counts() == {"matches": 2, "with_stats": 2, "player_rows": 4}
    n_calls = len(client.calls)
    assert asyncio.run(h.sync(force=True)) == 0               # nothing new, past season skipped
    assert not any("/statistics" in c for c in client.calls[n_calls:])
    snap = h.snapshot()
    assert snap.team_names[2824] == "Real Sociedad"
    assert len(snap.team_series[2824]) == 2 and 3 in snap.team_players[2824]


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
    picks = compute(quotes, Snap(), StreakSettings(), NOW)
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
    picks = compute(quotes, Snap(), StreakSettings(), NOW)
    assert len(picks) == 1
    pk = picks[0]
    assert (pk.hits, pk.n) == (14, 18) and pk.best_odds == 1.60


def test_filters_and_daily_list():
    st = StreakSettings()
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
    picks = compute([q("codere", TEAM, "away", SHOTS, 9.5, 2.40)], Snap(), StreakSettings(), late)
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
