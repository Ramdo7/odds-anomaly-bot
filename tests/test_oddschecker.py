"""Oddschecker España: parsing, bookmakers you bet at, and price feeds counted once."""
import asyncio
import html
import json
from datetime import datetime, timezone

from oddsbot.models import CORNERS, FOULS_COMMITTED, OVER, PLAYER, SHOTS, TEAM, UNDER, book_group, book_name
from oddsbot.notify import others_text
from oddsbot.sources import oddschecker as oc
from oddsbot.streaks import OUTLIER, StreakSettings, bettable_prices, compute, independent_others

from oddsbot.streaks import team_values

import pytest

from .synth import build
from .test_app import NOW, ladder, quote


@pytest.fixture(scope="module")
def league():
    return build()

LEAGUE_PAGE = (
    '<html><head></head><body><script id="cx-island-data" type="application/json">'
    + json.dumps({"abc-0": {"queries": [{"state": {"data": {"subevents": [
        {"id": 1, "name": "Aston Villa v Leeds", "startTime": "2026-12-26T12:30:00Z", "type": "MATCH",
         "inRunning": False, "urlPath": "/es/futbol/inglaterra/premier-league/aston-villa-v-leeds",
         "homeTeam": {"name": "Aston Villa"}, "awayTeam": {"name": "Leeds United"}},
        {"id": 2, "name": "Everton v Sunderland", "startTime": "2026-12-26T15:00:00Z", "type": "MATCH",
         "inRunning": True, "urlPath": "/es/futbol/inglaterra/premier-league/everton-v-sunderland",
         "homeTeam": {"name": "Everton"}, "awayTeam": {"name": "Sunderland"}},
    ]}}}]}})
    + "</script></body></html>")


def _market(mid, display, bet_type):
    raw = (f'{{"ocMarketId":[0,{mid}],"ocBetTypeId":[0,1062463632],"marketName":[0,"Aston Villa v Leeds#x"],'
           f'"marketDisplayName":[0,"{display}"],"betTypeName":[0,"{bet_type}"],"marketClassification":[0,"X"]}}')
    return html.escape(raw, quote=True)


MATCH_PAGE = "<astro-island props=\"" + ",".join([
    _market(3589800998, "Jugador - Faltas", "Player Fouls"),
    _market(3589809799, "Córners - Total equipo local", "Total Home Corners"),
    _market(3589562032, "Ganador", "Win Market"),
    _market(3589799522, "Player Shots On Target Outside Box", "Player Shots On Target Outside Box"),
]) + "\"></astro-island>"

FOULS_GRID = {"bets": [
    {"id": 1, "name": "Jean-Matteo Bahoya Over", "line": {"name": "2.5", "absolute": "2.5"}, "odds": [
        {"bookmakerCode": "HG", "status": "ACTIVE", "decimal": 5.0},
        {"bookmakerCode": "WH", "status": "ACTIVE", "decimal": 4.6},
        {"bookmakerCode": "WS", "status": "ACTIVE", "decimal": 4.5},     # bwin: read directly
        {"bookmakerCode": "MC", "status": "SUSPENDED", "decimal": 4.0},
        {"bookmakerCode": "XS", "status": "ACTIVE", "decimal": 6.0}]},   # Betfair exchange
]}
CORNERS_GRID = {"bets": [
    {"id": 2, "name": "Over", "line": {"name": "5.5", "absolute": "5.5"}, "odds": [
        {"bookmakerCode": "YOS", "status": "ACTIVE", "decimal": 2.14},
        {"bookmakerCode": "HG", "status": "ACTIVE", "decimal": 2.0}]},
    {"id": 3, "name": "Under", "line": {"name": "5.5", "absolute": "5.5"}, "odds": [
        {"bookmakerCode": "DZS", "status": "ACTIVE", "decimal": 1.68}]},
]}


def test_league_page_lists_matches_not_started():
    evs = oc.parse_league(LEAGUE_PAGE, "Premier League")
    assert len(evs) == 1
    e = evs[0]
    assert (e.home, e.away, e.league) == ("Aston Villa", "Leeds United", "Premier League")
    assert e.start == datetime(2026, 12, 26, 12, 30, tzinfo=timezone.utc)
    assert e.source_id == "/es/futbol/inglaterra/premier-league/aston-villa-v-leeds"
    assert oc.parse_league("<html>blocked</html>") == []


def test_match_page_market_ids():
    assert oc.parse_markets(MATCH_PAGE) == {"3589800998": "Player Fouls", "3589809799": "Total Home Corners"}


def test_grid_prices_per_bookmaker():
    fouls = oc.parse_grid(FOULS_GRID, "Player Fouls")
    assert sorted((r[0], r[6]) for r in fouls) == [("bet365", 5.0), ("williamhill", 4.6)]
    assert all(r[1:6] == (PLAYER, FOULS_COMMITTED, "Jean-Matteo Bahoya", 2.5, OVER) for r in fouls)
    corners = oc.parse_grid(CORNERS_GRID, "Total Home Corners")
    assert {(r[0], r[5], r[6]) for r in corners} == {("yosports", OVER, 2.14), ("bet365", OVER, 2.0),
                                                     ("dazn", UNDER, 1.68)}
    assert all(r[1:5] == (TEAM, CORNERS, "home", 5.5) for r in corners)


class _Resp:
    def __init__(self, text=None, data=None):
        self.text, self._data = text, data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class _Client:
    def __init__(self):
        self.calls = []

    async def get(self, url, **kw):
        self.calls.append((url, kw.get("impersonate"), (kw.get("headers") or {}).get("repub")))
        if "/grid/3589800998" in url:
            return _Resp(data=FOULS_GRID)
        if "/grid/3589809799" in url:
            return _Resp(data=CORNERS_GRID)
        if url.endswith("aston-villa-v-leeds"):
            return _Resp(text=MATCH_PAGE)
        return _Resp(text=LEAGUE_PAGE)


def test_source_reads_league_match_and_grids_and_caches():
    oc._markets_cache.clear()
    oc._prices_cache.clear()
    client = _Client()
    src = oc.Oddschecker(client, {"oddschecker": {"refresh_minutes": 10}})

    async def go():
        evs = await src.list_events({"name": "Premier League", "oddschecker": "inglaterra/premier-league"})
        qs = await src.event_quotes(evs[0])
        again = await src.event_quotes(evs[0])
        return evs, qs, again

    evs, qs, again = asyncio.run(go())
    assert {q.source for q in qs} == {"bet365", "williamhill", "yosports", "dazn"}
    assert all(q.event is evs[0] and q.group == "oddschecker" for q in qs)
    assert len(again) == len(qs)
    pages = [c for c in client.calls if "/grid/" not in c[0]]
    grids = [c for c in client.calls if "/grid/" in c[0]]
    assert all(imp == "safari" for _, imp, _ in pages)          # Cloudflare lets Safari in
    assert len(grids) == 2 and all(rep == "ES" for _, _, rep in grids)   # second read: from the cache
    assert src.list_events and asyncio.run(src.list_events({"name": "LaLiga"})) == []


def test_bookmaker_names_and_feeds():
    assert book_name("bet365") == "bet365" and book_name("888") == "888sport"
    assert book_group("marca") == book_group("versus")
    assert book_group("888") == book_group("williamhill")
    assert book_group("yosports") == book_group("leovegas")
    assert book_name("unknown") == "unknown" and book_group("unknown") == "unknown"


def test_bet_only_where_you_have_an_account():
    prices = {"bet365": 2.0, "marca": 2.4, "codere": 1.9}
    st = StreakSettings(bet_books=("bet365", "codere"))
    assert bettable_prices(prices, st) == {"bet365": 2.0, "codere": 1.9}
    assert bettable_prices(prices, StreakSettings()) == prices
    assert StreakSettings.from_cfg({"bet_at": ["bet365", 888]}).bet_books == ("bet365", "888")


def test_sister_bookmakers_count_once():
    prices = {"yosports": 2.3, "leovegas": 2.25, "monopoly": 2.2, "marca": 1.8, "versus": 1.75,
              "bet365": 1.7, "888": 1.72, "williamhill": 1.65}
    others = independent_others(prices, "yosports")
    # LeoVegas and MonoPoly are YoSports' own feed: not independent; Marca/Versus and 888/WH once each
    assert others == {"marca": 1.8, "888": 1.72, "bet365": 1.7}


def test_out_of_market_needs_independent_bookmakers(league):
    snap, _ = league
    values = team_values(snap, 1, SHOTS, StreakSettings())
    hot = next(k for k in range(30, 0, -1) if 0.4 <= sum(v >= k for v in values) / len(values) < 0.6) - 0.5
    base = StreakSettings(min_hit_rate=0.4)
    p_model = compute([quote("codere", TEAM, "home", SHOTS, hot, 5.0)], snap, base, NOW)[0].p_model
    best = round(1.05 / p_model, 2)
    other = round(1 / ((1.30 / best) * 1.07), 2)
    # Marca and Versus are one feed: only one "other bookmaker", not enough for an out-of-market pick
    qs = [quote("bet365", TEAM, "home", SHOTS, hot, best), quote("marca", TEAM, "home", SHOTS, hot, other),
          quote("versus", TEAM, "home", SHOTS, hot, other)]
    assert compute(qs, snap, base, NOW) == []
    qs.append(quote("betfair", TEAM, "home", SHOTS, hot, other))
    picks = compute(qs, snap, base, NOW)
    assert len(picks) == 1 and picks[0].method == OUTLIER and picks[0].best_source == "bet365"
    assert set(picks[0].other_odds) == {"marca", "betfair"}
    # nobody you bet at prices the line: no pick
    only_ref = [q for q in qs if q.source != "bet365"]
    assert compute(only_ref, snap, StreakSettings(min_hit_rate=0.4, bet_books=("codere",)), NOW) == []


def test_model_pick_is_priced_where_you_bet(league):
    snap, _ = league
    hot, _ = ladder(snap, 2)
    qs = [quote("codere", TEAM, "away", SHOTS, hot, 4.0), quote("bwin", TEAM, "away", SHOTS, hot, 3.5),
          quote("marca", TEAM, "away", SHOTS, hot, 4.5)]
    assert compute(qs, snap, StreakSettings(), NOW)[0].best_source == "marca"
    # Marca pays more, but you have no account there: Codere is the price to take
    pk = compute(qs, snap, StreakSettings(bet_books=("codere", "bwin")), NOW)[0]
    assert pk.best_source == "codere" and pk.best_odds == 4.0 and pk.other_odds == {"bwin": 3.5, "marca": 4.5}


def test_many_other_bookmakers_are_shortened_in_messages():
    from types import SimpleNamespace
    pk = SimpleNamespace(other_odds={"bet365": 1.8, "888": 1.75, "betfair": 1.7, "dazn": 1.65, "marca": 1.6,
                                     "codere": 1.55})
    text = others_text(pk)
    assert text.startswith("bet365 1,80 · 888sport 1,75") and text.endswith("y 2 más")
    assert "Codere" not in text
