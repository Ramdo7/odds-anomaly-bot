from datetime import datetime, timezone

from oddsbot.models import CORNERS, MATCH, OVER, PLAYER, SHOTS, SHOTS_ON_TARGET, TEAM, UNDER
from oddsbot.sources.e888 import E888, parse_event, parse_events

LIST = {"events": {"8713374": {
    "id": 8713374, "slug": "deportivo-la-coruna-vs-real-madrid", "name": "Deportivo La Coruña contra Real Madrid",
    "start_time": "2026-12-20T20:00:00+00:00", "event_status": "PENDING", "inplay": False, "betable": True,
    "competitors": {"332762": {"name": "Deportivo La Coruña", "is_home_team": True},
                    "335515": {"name": "Real Madrid", "is_home_team": False}}},
    "1": {"id": 1, "slug": "x", "name": "A contra B", "start_time": "2026-12-19T20:00:00+00:00",
          "event_status": "STARTED", "inplay": True, "competitors": {}}}}


def sel(market, name, price, sov="", active=True):
    return {"market_name": market, "name": name, "decimal_price": str(price), "special_odds_value": sov,
            "active": active, "visible": "1", "suspended": False}


# same nesting as the real API: markets -> group -> market id -> {schema, line: {selection id: selection}}
DETAIL = {"event": {"markets": {"35": {
    "1": {"schema": "6", " 1": {"a": sel("Player to Have One or More Shots at Goal", "Endrick", 1.03)}},
    "2": {"schema": "6", " 1": {"b": sel("Player Over 2 Shots", "Endrick", 1.11),
                                "c": sel("Over 2 Shots On Target", "Endrick", 2.63),
                                "d": sel("Over 4 Shots on Target", "Endrick", 9.0, active=False)}},
    "3": {"schema": "6", " 1": {"e": sel("Home Total Match Shots", "Por encima de 17", 1.70),
                                "f": sel("Away Total Match Shots On Target", "Por encima de 5", 1.95)}},
    "4": {"schema": "6", "2.5": {"g": sel("Home Team Corners Over/Under", "Over (2.5)", 1.05, "2.5"),
                                 "h": sel("Home Team Corners Over/Under", "Under (2.5)", 11.0, "2.5")}},
    "5": {"schema": "6", "9.5": {"i": sel("Total Corners Over/Under", "Over (9.5)", 1.9, "9.5")}},
    "6": {"schema": "6", " 1": {"j": sel("Correct Score", "1:0", 7.0)}}}}}}


def test_888_events_and_markets():
    evs = parse_events(LIST, "LaLiga")
    assert len(evs) == 1
    ev = evs[0]
    assert (ev.home, ev.away, ev.source_id) == ("Deportivo La Coruña", "Real Madrid",
                                                "deportivo-la-coruna-vs-real-madrid/8713374")
    assert ev.start == datetime(2026, 12, 20, 20, tzinfo=timezone.utc)
    qs = parse_event(E888(None, {}), ev, DETAIL)
    got = {(q.stat, q.scope, q.subject, q.line, q.side, q.odds) for q in qs}
    assert got == {
        (SHOTS, PLAYER, "Endrick", 0.5, OVER, 1.03),
        (SHOTS, PLAYER, "Endrick", 2.5, OVER, 1.11),             # "Over 2" = 3 or more
        (SHOTS_ON_TARGET, PLAYER, "Endrick", 2.5, OVER, 2.63),
        (SHOTS, TEAM, "home", 17.5, OVER, 1.70),                 # "Por encima de 17" = 18+
        (SHOTS_ON_TARGET, TEAM, "away", 5.5, OVER, 1.95),
        (CORNERS, TEAM, "home", 2.5, OVER, 1.05),
        (CORNERS, TEAM, "home", 2.5, UNDER, 11.0),
        (CORNERS, MATCH, "match", 9.5, OVER, 1.9),
    }
