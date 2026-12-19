"""Codere (m.apuestas.codere.es) — public JSON API, no session needed.

Sportium and Marcaapuestas showed identical player prices, so they are treated as
the same group: a Codere quote is never compared against them.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from ..models import (CARDS, CORNERS, SAVES, FOULS_COMMITTED, FOULS_WON, MATCH, OVER, PLAYER, SHOTS,
                      SHOTS_ON_TARGET, TACKLES, TEAM, Event, Quote)
from ..names import pick_team
from .base import Source, parse_over_under, parse_plus

BASE = "https://m.apuestas.codere.es/NavigationService"
CATEGORIES = {"JUGADORES", "TIROS", "ESTADÍSTICAS", "CORNERS", "TARJETAS"}

_PLAYER = re.compile(r"^(\d+)\+ (Faltas Recibidas|Faltas Cometidas|Entradas|Tiros a Puerta|Tiros|Paradas del Portero)$")
_PLAYER_STAT = {
    "Paradas del Portero": SAVES,
    "Faltas Recibidas": FOULS_WON, "Faltas Cometidas": FOULS_COMMITTED,
    "Entradas": TACKLES, "Tiros": SHOTS, "Tiros a Puerta": SHOTS_ON_TARGET,
}
_TEAM_LADDER = re.compile(r"^(Tiros a Puerta|Tiros|Faltas Cometidas|Entradas) - (.+)$")
_TEAM_STAT = {
    "Tiros": SHOTS, "Tiros a Puerta": SHOTS_ON_TARGET,
    "Faltas Cometidas": FOULS_COMMITTED, "Entradas": TACKLES,
}
_MATCH_OU = {"Más/Menos Tiros": SHOTS, "Más/Menos Tiros a Puerta": SHOTS_ON_TARGET,
             "Total Córner Más/Menos": CORNERS, "Total Tarjetas Más/Menos": CARDS}
_TEAM_CORNERS = re.compile(r"^Total (Córners|Tarjetas) Más/Menos (.+)$")
_DATE = re.compile(r"/Date\((\d+)\)/")


def parse_events(data: list, league_name: str = "") -> list[Event]:
    events = []
    for e in data:
        if e.get("isLive") or e.get("Locked"):
            continue
        m = _DATE.search(e.get("StartDate") or "")
        if not m:
            continue
        start = datetime.fromtimestamp(int(m.group(1)) / 1000, tz=timezone.utc)
        sr = e.get("StatisticsId")
        events.append(Event(
            source="codere", source_id=str(e["NodeId"]),
            home=e.get("ParticipantHome") or e["Name"].split(" - ")[0],
            away=e.get("ParticipantAway") or e["Name"].split(" - ")[-1],
            start=start, sr_id=int(sr) if sr and str(sr).isdigit() else None,
            league=league_name,
        ))
    return events


def parse_games(src: Source, event: Event, games: list) -> list[Quote]:
    quotes: list[Quote] = []
    for g in games:
        name = (g.get("Name") or "").strip()
        if g.get("Locked"):
            continue
        results = [r for r in g.get("Results") or [] if not r.get("Locked") and r.get("Odd")]

        m = _PLAYER.match(name)
        if m:
            line = int(m.group(1)) - 0.5
            stat = _PLAYER_STAT[m.group(2)]
            for r in results:
                quotes.append(src.quote(event, stat, PLAYER, r["Name"].strip(), line, OVER,
                                        r["Odd"], name))
            continue

        m = _TEAM_LADDER.match(name)
        if m:
            side_team = pick_team(m.group(2), event.home, event.away)
            if side_team:
                for r in results:
                    line = parse_plus(r["Name"])
                    if line is not None:
                        quotes.append(src.quote(event, _TEAM_STAT[m.group(1)], TEAM, side_team,
                                                line, OVER, r["Odd"], f"{name} {r['Name']}"))
            continue

        if name in _MATCH_OU:
            for r in results:
                ou = parse_over_under(r["Name"])
                if ou:
                    quotes.append(src.quote(event, _MATCH_OU[name], MATCH, "match", ou[1], ou[0],
                                            r["Odd"], f"{name} {r['Name']}"))
            continue

        m = _TEAM_CORNERS.match(name)
        if m:
            side_team = pick_team(m.group(2), event.home, event.away)
            stat = CORNERS if m.group(1) == "Córners" else CARDS
            if side_team:
                for r in results:
                    ou = parse_over_under(r["Name"])
                    if ou:
                        quotes.append(src.quote(event, stat, TEAM, side_team, ou[1], ou[0],
                                                r["Odd"], f"{name} {r['Name']}"))
    return quotes


class Codere(Source):
    name = "codere"
    group = "codere"

    async def list_events(self, league: dict) -> list[Event]:
        lid = league.get("codere")
        if not lid:
            return []
        data = await self.get_json(f"{BASE}/Event/GetEvents", params={"parentId": lid, "gameTypes": ""})
        return parse_events(data, league["name"])

    async def event_quotes(self, event: Event) -> list[Quote]:
        cats = await self.get_json(f"{BASE}/Category/GetCategoryNoLiveInfos",
                                   params={"parentid": event.source_id})
        quotes: list[Quote] = []
        for c in cats:
            if c.get("CategoryName") not in CATEGORIES:
                continue
            games = await self.get_json(f"{BASE}/Game/GetGamesNoLiveByCategoryInfo",
                                        params={"parentid": event.source_id,
                                                "categoryInfoId": c["CategoryId"]})
            quotes.extend(parse_games(self, event, games))
        return quotes
