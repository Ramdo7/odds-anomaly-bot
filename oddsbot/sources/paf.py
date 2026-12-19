"""Paf (paf.es) — Kambi offering API, public. English labels are stable across locales."""
from __future__ import annotations

import re
from datetime import datetime

from ..models import (CARDS, CORNERS, SAVES, FOULS_COMMITTED, MATCH, OVER, PLAYER, SHOTS, SHOTS_ON_TARGET,
                      TEAM, UNDER, Event, Quote)
from ..names import pick_team
from .base import Source

BASE = "https://eu.offering-api.kambicdn.com/offering/v2018/pafes"
PARAMS = {"lang": "es_ES", "market": "ES"}

_PLAYER = {
    "Player's fouls conceded": FOULS_COMMITTED,
    "Player's shots on target": SHOTS_ON_TARGET,
    "Player's shots": SHOTS,
}
_TEAM = re.compile(r"^Total (Shots on Target|Shots|Fouls conceded|Corners) by (.+?)(?: \(Settled.*\))?$")
_MATCH = re.compile(r"^Total (Shots on Target|Shots|Fouls conceded|Corners|Cards)(?: \(Settled.*\))?$")
_TEAM_CARDS = re.compile(r"^Total Cards - (.+)$")
_TEAM_SAVES = re.compile(r"^Goalkeeper Saves - (.+?)(?: \(Settled.*\))?$")
_MATCH_SAVES = re.compile(r"^Goalkeeper Saves(?: \(Settled.*\))?$")
_STAT = {"Shots": SHOTS, "Shots on Target": SHOTS_ON_TARGET,
         "Fouls conceded": FOULS_COMMITTED, "Corners": CORNERS, "Cards": CARDS}


def _strip_settled(label: str) -> str:
    return re.sub(r"\s*\(Settled.*\)$", "", label).strip()


def parse_events(data: dict, league_name: str = "") -> list[Event]:
    events = []
    for item in data.get("events", []):
        e = item.get("event", {})
        if e.get("state") != "NOT_STARTED":
            continue
        events.append(Event(
            source="paf", source_id=str(e["id"]), home=e.get("homeName", ""),
            away=e.get("awayName", ""),
            start=datetime.fromisoformat(e["start"].replace("Z", "+00:00")),
            league=league_name,
        ))
    return events


def parse_betoffers(src: Source, event: Event, data: dict) -> list[Quote]:
    quotes: list[Quote] = []
    for bo in data.get("betOffers", []):
        label = (bo.get("criterion") or {}).get("englishLabel", "")
        if any(w in label for w in ("half", "Half", "Interval", "1st", "2nd")):
            continue
        base = _strip_settled(label)
        outs = [o for o in bo.get("outcomes", []) if o.get("status") == "OPEN" and o.get("odds")]

        if base in _PLAYER:
            for o in outs:
                if o.get("type") != "OT_OVER" or not o.get("participant") or o.get("line") is None:
                    continue
                quotes.append(src.quote(event, _PLAYER[base], PLAYER, o["participant"],
                                        o["line"] / 1000, OVER, o["odds"] / 1000, label))
            continue

        m = _TEAM.match(label)
        scope, subject = None, None
        cards = _TEAM_CARDS.match(label)
        saves = _TEAM_SAVES.match(label)
        if m:
            subject = pick_team(m.group(2), event.home, event.away)
            scope = TEAM if subject else None
            stat = _STAT[m.group(1)]
        elif cards:
            subject = pick_team(cards.group(1), event.home, event.away)
            scope = TEAM if subject else None
            stat = CARDS
        elif saves:
            subject = pick_team(saves.group(1), event.home, event.away)
            scope = TEAM if subject else None
            stat = SAVES
        elif _MATCH_SAVES.match(label):
            scope, subject, stat = MATCH, "match", SAVES
        else:
            m = _MATCH.match(label)
            if m:
                scope, subject, stat = MATCH, "match", _STAT[m.group(1)]
        if not scope:
            continue
        for o in outs:
            side = {"OT_OVER": OVER, "OT_UNDER": UNDER}.get(o.get("type"))
            if side and o.get("line") is not None:
                quotes.append(src.quote(event, stat, scope, subject, o["line"] / 1000, side,
                                        o["odds"] / 1000, label))
    return quotes


class Paf(Source):
    name = "paf"
    group = "kambi"

    async def list_events(self, league: dict) -> list[Event]:
        path = league.get("paf")
        if not path:
            return []
        data = await self.get_json(f"{BASE}/listView/{path}/all/matches.json", params=PARAMS)
        return parse_events(data, league["name"])

    async def event_quotes(self, event: Event) -> list[Quote]:
        data = await self.get_json(f"{BASE}/betoffer/event/{event.source_id}.json", params=PARAMS)
        return parse_betoffers(self, event, data)
