"""888sport (888sport.es) — Spectate JSON API.

The API answers 406 unless the cookie `spectate_client_ver` is present. The website sets it
from an inline script (document.cookie = "spectate_client_ver=3.5; ..."), so the bot reads the
version from the page HTML and sets the same cookie.
Market names are in English and stable; "Over N" always means more than N (N+1 or more):
888's "Over 2 Shots On Target" at 2.63 matched Codere's "3+ tiros a puerta" at 2.65.
"""
from __future__ import annotations

import re
from datetime import datetime

from ..models import CORNERS, MATCH, OVER, PLAYER, SHOTS, SHOTS_ON_TARGET, TEAM, UNDER, Event, Quote
from .base import Source

SITE = "https://www.888sport.es/"
API = "https://spectate-web.888sport.es/spectate"

_PLAYER_OVER = re.compile(r"^(?:Player )?Over (\d+) (Shots?|Shots [Oo]n Target)$")
_PLAYER_ONE = {"Player to Have One or More Shots at Goal": SHOTS,
               "Player to Have One or More Shots on Target": SHOTS_ON_TARGET}
_TEAM_SHOTS = re.compile(r"^(Home|Away) Total Match Shots( On Target)?$")
_MATCH_SHOTS = re.compile(r"^Total Match Shots( On Target)?$")
_TEAM_CORNERS = re.compile(r"^(Home|Away) Team Corners Over/Under$")
_NUMBER = re.compile(r"(\d+(?:[.,]\d+)?)")
_CLIENT_VER = re.compile(r"spectate_client_ver=([\d.]+)")
DEFAULT_CLIENT_VER = "3.5"


def _flatten(node, out: list) -> list:
    """Selections are nested several levels deep; collect every dict that has a price."""
    if isinstance(node, dict):
        if "decimal_price" in node and "market_name" in node:
            out.append(node)
        else:
            for v in node.values():
                _flatten(v, out)
    return out


def _side_and_line(sel: dict) -> tuple[str, float] | None:
    """'Por encima de 17' -> over 17.5 ; 'Over (2.5)' -> over 2.5 ; 'Under (2.5)' -> under 2.5."""
    name = (sel.get("name") or "").strip().lower()
    m = _NUMBER.search(name)
    if not m:
        return None
    value = float(m.group(1).replace(",", "."))
    side = UNDER if name.startswith(("under", "por debajo", "menos")) else OVER
    if value == int(value):          # whole numbers mean "more than N"
        value += 0.5
    return side, value


def parse_events(data: dict, league_name: str = "") -> list[Event]:
    events = []
    for e in (data.get("events") or {}).values():
        if e.get("inplay") or e.get("event_status") != "PENDING" or not e.get("betable", True):
            continue
        comps = list((e.get("competitors") or {}).values())
        home = next((c["name"] for c in comps if c.get("is_home_team")), None)
        away = next((c["name"] for c in comps if not c.get("is_home_team")), None)
        if not home or not away:
            home, _, away = (e.get("name") or "").partition(" contra ")
        events.append(Event(
            source="888sport", source_id=f"{e['slug']}/{e['id']}", home=home, away=away,
            start=datetime.fromisoformat(e["start_time"]), league=league_name))
    return events


def parse_event(src: Source, event: Event, data: dict) -> list[Quote]:
    quotes: list[Quote] = []
    markets = ((data.get("event") or {}).get("markets")) or {}
    for sel in _flatten(markets, []):
        if not sel.get("active", True) or sel.get("suspended") or str(sel.get("visible", "1")) != "1":
            continue
        try:
            odds = float(sel["decimal_price"])
        except (TypeError, ValueError):
            continue
        if odds <= 1.0:
            continue
        mname = (sel.get("market_name") or "").strip()
        label = f"{mname} {sel.get('name', '')}"

        if mname in _PLAYER_ONE:
            quotes.append(src.quote(event, _PLAYER_ONE[mname], PLAYER, sel["name"].strip(), 0.5, OVER, odds, label))
            continue
        m = _PLAYER_OVER.match(mname)
        if m:
            stat = SHOTS_ON_TARGET if "target" in m.group(2).lower() else SHOTS
            quotes.append(src.quote(event, stat, PLAYER, sel["name"].strip(), int(m.group(1)) + 0.5,
                                    OVER, odds, label))
            continue

        scope = subject = stat = None
        m = _TEAM_SHOTS.match(mname)
        if m:
            scope, subject = TEAM, ("home" if m.group(1) == "Home" else "away")
            stat = SHOTS_ON_TARGET if m.group(2) else SHOTS
        elif (m := _MATCH_SHOTS.match(mname)):
            scope, subject, stat = MATCH, "match", SHOTS_ON_TARGET if m.group(1) else SHOTS
        elif (m := _TEAM_CORNERS.match(mname)):
            scope, subject, stat = TEAM, ("home" if m.group(1) == "Home" else "away"), CORNERS
        elif mname == "Total Corners Over/Under":
            scope, subject, stat = MATCH, "match", CORNERS
        if not scope:
            continue
        sl = _side_and_line(sel)
        if sl:
            quotes.append(src.quote(event, stat, scope, subject, sl[1], sl[0], odds, label))
    return quotes


class E888(Source):
    name = "888sport"
    group = "888sport"
    concurrency = 3

    async def _cookies(self) -> None:
        r = await self.client.get(SITE)
        r.raise_for_status()
        m = _CLIENT_VER.search(r.text)
        version = m.group(1) if m else DEFAULT_CLIENT_VER
        self.client.cookies.set("spectate_client_ver", version, domain=".888sport.es", path="/")

    async def list_events(self, league: dict) -> list[Event]:
        path = league.get("e888")
        if not path:
            return []
        await self._cookies()
        data = await self.get_json(f"{API}/sportsbook-req/getTournamentMatches/{path}",
                                   headers={"Referer": SITE})
        events = parse_events(data, league["name"])
        for e in events:
            e.league = path                     # remembered for the event URL
        return events

    async def event_quotes(self, event: Event) -> list[Quote]:
        data = await self.get_json(f"{API}/sportsbook/getEventData/{event.league}/{event.source_id}",
                                   headers={"Referer": SITE})
        return parse_event(self, event, data)
