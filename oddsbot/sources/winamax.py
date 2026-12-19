"""Winamax (winamax.es).

Real browsers get the full odds embedded in each page (`var PRELOADED_STATE = {...}`),
but servers get an empty shell. The same data comes from Winamax's Socket.IO server
(Engine.IO v3, long-polling): send `["m", {"requestId": <uuid>, "route": "tournament:36"}]`
or `"match:<id>"` and wait for the reply carrying the same requestId. The reply has the
same shape as PRELOADED_STATE (matches / bets / outcomes / odds).
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from datetime import datetime, timezone

from ..models import (CARDS, CORNERS, SAVES, FOULS_COMMITTED, FOULS_WON, MATCH, OVER, PLAYER, SHOTS,
                      SHOTS_ON_TARGET, TEAM, Event, Quote)
from ..names import pick_team
from .base import Source, parse_over_under

BASE = "https://www.winamax.es/apuestas-deportivas"
SOCKET_URL = "https://sports-eu-west-3.winamax.es/uof-sports-server/socket.io/"
SOCKET_VERSION = "3.79.0"     # front-end version the site announces; override in config
REPLY_TIMEOUT = 15.0
_STATE = re.compile(r"var PRELOADED_STATE\s*=\s*")

_PLAYER = re.compile(r"^(Recibe|Comete|Realiza) (\d+) o más (faltas|remates a puerta|remates)$")
_TEAM = re.compile(r"^Número de (tiros a puerta|tiros|faltas cometidas)(?: por (.+))?$")
_CORNERS = re.compile(r"^Número total córneres(?: (.+))?$")
_CARDS = re.compile(r"^Número total de tarjetas(?: (.+))?$")
_SAVES = re.compile(r"^Número (?:total )?de paradas(?: del portero)?(?: (?:de|por) (.+))?$")
_STAT = {"tiros": SHOTS, "tiros a puerta": SHOTS_ON_TARGET, "faltas cometidas": FOULS_COMMITTED}


def extract_state(html: str) -> dict:
    m = _STATE.search(html)
    if not m:
        raise ValueError("PRELOADED_STATE not found (page layout changed or request blocked)")
    # the same <script> also defines BETTING_CONFIGURATION, so decode exactly one object
    state, _ = json.JSONDecoder().raw_decode(html, m.end())
    return state


def decode_payload(text: str) -> list[str]:
    """Engine.IO v3 polling payload: '<len>:<packet><len>:<packet>...'."""
    packets, i = [], 0
    while i < len(text):
        colon = text.find(":", i)
        if colon < 0:
            break
        try:
            n = int(text[i:colon])
        except ValueError:
            break
        packets.append(text[colon + 1:colon + 1 + n])
        i = colon + 1 + n
    return packets


def encode_packet(packet: str) -> str:
    return f"{len(packet)}:{packet}"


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
            else:
                m = _CARDS.match(title)
                if m:
                    stat, team = CARDS, m.group(1)
                elif (m := _SAVES.match(title)):
                    stat, team = SAVES, m.group(1)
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
    concurrency = 2

    def _params(self, sid: str | None = None) -> dict:
        p = {"language": "ES", "version": self.settings.get("winamax_version", SOCKET_VERSION),
             "embed": "false", "EIO": "3", "transport": "polling", "t": str(time.time_ns())}
        if sid:
            p["sid"] = sid
        return p

    async def request(self, payload: dict, timeout: float = REPLY_TIMEOUT) -> dict:
        """Open a Socket.IO session, send one 'm' request and return the matching reply."""
        async with self._sem:
            r = await self.client.get(SOCKET_URL, params=self._params())
            r.raise_for_status()
            packets = decode_payload(r.text)
            if not packets or not packets[0].startswith("0"):
                raise RuntimeError(f"unexpected Socket.IO handshake: {r.text[:80]!r}")
            sid = json.loads(packets[0][1:])["sid"]

            rid = str(uuid.uuid4())
            body = encode_packet("42" + json.dumps(["m", {"requestId": rid, **payload}]))
            r = await self.client.post(SOCKET_URL, params=self._params(sid), data=body,
                                       headers={"Content-Type": "text/plain;charset=UTF-8"})
            r.raise_for_status()

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                r = await self.client.get(SOCKET_URL, params=self._params(sid))
                r.raise_for_status()
                for pk in decode_payload(r.text):
                    if not pk.startswith("42"):
                        continue          # '40' connect ack, '3' pong, …
                    event, *args = json.loads(pk[2:])
                    data = args[0] if args else None
                    if event == "m" and isinstance(data, dict) and data.get("requestId") == rid:
                        return data
                await asyncio.sleep(0.2)
            raise TimeoutError(f"Winamax did not answer {payload.get('route')} in {timeout:.0f}s")

    async def list_events(self, league: dict) -> list[Event]:
        path = league.get("winamax")
        if not path:
            return []
        tid = int(str(path).split("/")[-1])
        state = await self.request({"route": f"tournament:{tid}"})
        if not state.get("matches"):
            raise RuntimeError("Winamax returned no matches for the tournament")
        return parse_events(state, tid, league["name"])

    async def event_quotes(self, event: Event) -> list[Quote]:
        state = await self.request({"route": f"match:{event.source_id}"})
        return parse_match(self, event, state)
