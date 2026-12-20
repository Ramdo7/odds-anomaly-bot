"""bwin (bwin.es) — CDS API. Needs the public access id the website uses.

Get it once from the browser console on bwin.es:  clientConfig.msConnection.pushAccessId
and put it in BWIN_ACCESS_ID.

bwin's "faltas" player market ("Jugador - Total de faltas") is NOT used: compared player by player
with Paf's fouls committed (Chelsea - Aston Villa, 20/12/2026) it matches neither "committed"
(Buendía 3+ at 2.30 when Paf paid 2.05 for 2+ committed) nor "committed + won" (Cash 3+ at 2.65
when Paf paid 2.35 for 3+ committed). Reading it either way produced false picks of +50/+150 % EV.
"""
from __future__ import annotations

import os
import re
from datetime import datetime

from ..models import (CARDS, CORNERS, MATCH, OVER, PLAYER, SAVES, SHOTS, SHOTS_ON_TARGET,
                      TACKLES, TEAM, Event, Quote)
from ..names import pick_team
from .base import Source, parse_over_under, parse_plus

BASE = "https://www.bwin.es/cds-api/bettingoffer"

_PLAYER = re.compile(r"^(\d+) o más (entradas|faltas|tiros a portería|tiros)$")
_PLAYER_STAT = {"entradas": TACKLES, "faltas": None,        # ambiguous: skipped (see above)
                "tiros a portería": SHOTS_ON_TARGET, "tiros": SHOTS}
_TEAM_SHOTS = re.compile(r"^(.+): (Tiros a portería|Tiros|Paradas del portero)$")
_TEAM_CORNERS = re.compile(r"^(.+) - Total de (córners|tarjetas)$")


class BwinMissingKey(RuntimeError):
    pass


def _common() -> dict:
    key = os.environ.get("BWIN_ACCESS_ID", "").strip()
    if not key:
        raise BwinMissingKey("BWIN_ACCESS_ID is not set")
    return {"x-bwin-accessid": key, "lang": "es", "country": "ES", "userCountry": "ES"}


def parse_events(data: dict, league_name: str = "") -> list[Event]:
    events = []
    for f in data.get("fixtures", []):
        if f.get("stage") != "PreMatch":
            continue
        teams = {p.get("properties", {}).get("type"): p["name"]["value"]
                 for p in f.get("participants", []) if p.get("properties")}
        home, away = teams.get("HomeTeam"), teams.get("AwayTeam")
        if not home or not away:
            continue
        br = (f.get("addons") or {}).get("betRadar")
        events.append(Event(
            source="bwin", source_id=str(f["id"]), home=home, away=away,
            start=datetime.fromisoformat(f["startDate"].replace("Z", "+00:00")),
            sr_id=int(br) if br else None, league=league_name,
        ))
    return events


def parse_fixture(src: Source, event: Event, data: dict) -> list[Quote]:
    quotes: list[Quote] = []
    for mk in (data.get("fixture") or {}).get("optionMarkets", []):
        if mk.get("status") != "Visible":
            continue
        name = mk["name"]["value"].strip()
        opts = [(o["name"]["value"].strip(), (o.get("price") or {}).get("odds"))
                for o in mk.get("options", []) if o.get("status") == "Visible"]
        opts = [(n, p) for n, p in opts if p]

        m = _PLAYER.match(name)
        if m:
            line = int(m.group(1)) - 0.5
            if _PLAYER_STAT[m.group(2)] is None:
                continue
            for player, price in opts:
                quotes.append(src.quote(event, _PLAYER_STAT[m.group(2)], PLAYER, player, line,
                                        OVER, price, name))
            continue

        m = _TEAM_SHOTS.match(name)
        if m:
            team = pick_team(m.group(1), event.home, event.away)
            stat = {"Tiros a portería": SHOTS_ON_TARGET, "Tiros": SHOTS}.get(m.group(2), SAVES)
            if team:
                for label, price in opts:
                    line = parse_plus(label)
                    ou = (OVER, line) if line is not None else parse_over_under(label)
                    if ou:
                        quotes.append(src.quote(event, stat, TEAM, team, ou[1], ou[0], price,
                                                f"{name} {label}"))
            continue

        scope, subject, stat = None, None, CORNERS
        if name in ("Total de córners", "Número de tarjetas en total"):
            scope, subject = MATCH, "match"
            stat = CORNERS if "córners" in name else CARDS
        else:
            m = _TEAM_CORNERS.match(name)
            if m:
                subject = pick_team(m.group(1), event.home, event.away)
                scope = TEAM if subject else None
                stat = CORNERS if m.group(2) == "córners" else CARDS
        if scope:
            for label, price in opts:
                ou = parse_over_under(label)
                if ou:
                    quotes.append(src.quote(event, stat, scope, subject, ou[1], ou[0], price,
                                            f"{name} {label}"))
    return quotes


class Bwin(Source):
    name = "bwin"
    group = "bwin"

    async def list_events(self, league: dict) -> list[Event]:
        cid = league.get("bwin")
        if not cid:
            return []
        params = {**_common(), "fixtureTypes": "Standard", "state": "Latest",
                  "offerMapping": "Filtered", "offerCategories": "Gridable",
                  "fixtureCategories": "Gridable,NonGridable,Other", "sportIds": 4,
                  "competitionIds": cid, "skip": 0, "take": 100, "sortBy": "StartDate"}
        return parse_events(await self.get_json(f"{BASE}/fixtures", params=params), league["name"])

    async def event_quotes(self, event: Event) -> list[Quote]:
        params = {**_common(), "offerMapping": "Filtered", "scoreboardMode": "Full",
                  "fixtureIds": event.source_id, "state": "Latest",
                  "includePrecreatedBetBuilder": "false", "supportVirtual": "false",
                  "useRegionalisedConfiguration": "true", "includeRelatedFixtures": "false",
                  "statisticsModes": "None"}
        return parse_fixture(self, event, await self.get_json(f"{BASE}/fixture-view", params=params))
