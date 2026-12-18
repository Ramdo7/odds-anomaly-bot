"""Winamax (winamax.es) — every page embeds its full state as `var PRELOADED_STATE = {...};`."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from ..models import (CORNERS, FOULS_COMMITTED, FOULS_WON, MATCH, OVER, PLAYER, SHOTS,
                      SHOTS_ON_TARGET, TEAM, Event, Quote)
from ..names import pick_team
from .base import Source, parse_over_under

BASE = "https://www.winamax.es/apuestas-deportivas"
_STATE = re.compile(r"var PRELOADED_STATE\s*=\s*")

_PLAYER = re.compile(r"^(Recibe|Comete|Realiza) (\d+) o más (faltas|remates a puerta|remates)$")
_TEAM = re.compile(r"^Número de (tiros a puerta|tiros|faltas cometidas)(?: por (.+))?$")
_CORNERS = re.compile(r"^Número total córneres(?: (.+))?$")
_STAT = {"tiros": SHOTS, "tiros a puerta": SHOTS_ON_TARGET, "faltas cometidas": FOULS_COMMITTED}


def extract_state(html: str) -> dict:
    m = _STATE.search(html)
    if not m:
        raise ValueError("PRELOADED_STATE not found (page layout changed or request blocked)")
    # the same <script> also defines BETTING_CONFIGURATION, so decode exactly one object
    state, _ = json.JSONDecoder().raw_decode(html, m.end())
    return state


def parse_events(state: dict, tournament_id: int, league_name: str = "") -> list[Event]:
    events = []
    for m in (state.get("matches") or {}).values():
        if m.get("tournamentId") != tournament_id or m.get("status") != "PREMATCH":
            continue
        events.append(Event(
            source="winamax", source_id=str(m["matchId"]),
            home=m.get("competitor1Name", ""), away=m.get("competitor2Name", ""),
            start=datetime.fromtimestamp(m["matchStart"], tz=timezone.utc),
            sr_id=int(m["matchId"]), league=league_name,
        ))
    return events


def _player_stat(verb: str, what: str) -> str | None:
    if what == "faltas":
        return FOULS_WON if verb == "Recibe" else FOULS_COMMITTED if verb == "Comete" else None
    if verb == "Realiza":
        return SHOTS_ON_TARGET if what == "remates a puerta" else SHOTS
    return None


def parse_match(src: Source, event: Event, state: dict) -> list[Quote]:
    bets, outcomes, odds = state.get("bets") or {}, state.get("outcomes") or {}, state.get("odds") or {}
    quotes: list[Quote] = []
    for bet in bets.values():
        if str(bet.get("matchId")) != event.source_id or not bet.get("available", True):
            continue
        title = (bet.get("betTitle") or "").strip()
        items = []
        for oid in bet.get("outcomes") or []:
            o = outcomes.get(str(oid)) or outcomes.get(oid)
            price = odds.get(str(oid)) or odds.get(oid)
            if o and price and o.get("available", True):
                items.append(((o.get("label") or "").strip(), price))

        m = _PLAYER.match(title)
        if m:
            stat = _player_stat(m.group(1), m.group(3))
            if stat:
                line = int(m.group(2)) - 0.5
                for label, price in items:
                    quotes.append(src.quote(event, stat, PLAYER, label, line, OVER, price, title))
            continue

        stat, scope, subject = None, None, None
        m = _TEAM.match(title)
        if m:
            stat = _STAT[m.group(1)]
            team = m.group(2)
        else:
            m = _CORNERS.match(title)
            if m:
                stat, team = CORNERS, m.group(1)
        if not stat:
            continue
        if team:
            subject = pick_team(team.strip(), event.home, event.away)
            scope = TEAM if subject else None
        else:
            scope, subject = MATCH, "match"
        if not scope:
            continue
        for label, price in items:
            ou = parse_over_under(label)
            if ou:
                quotes.append(src.quote(event, stat, scope, subject, ou[1], ou[0], price,
                                        f"{title} {label}"))
    return quotes


class Winamax(Source):
    name = "winamax"
    group = "winamax"
    concurrency = 2   # pages are ~1 MB each

    async def list_events(self, league: dict) -> list[Event]:
        path = league.get("winamax")
        if not path:
            return []
        state = extract_state(await self.get_text(f"{BASE}/sports/{path}"))
        if not state.get("matches"):
            # outside Spain Winamax serves a stub page with no matches instead of an error
            raise RuntimeError("Winamax returned no matches: probably blocked (needs a Spanish IP)")
        tid = int(str(path).split("/")[-1])
        return parse_events(state, tid, league["name"])

    async def event_quotes(self, event: Event) -> list[Quote]:
        state = extract_state(await self.get_text(f"{BASE}/match/{event.source_id}"))
        return parse_match(self, event, state)
