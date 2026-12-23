"""Oddschecker España: the prices of many Spanish bookmakers (bet365, 888, Betfair...) in one place.

* League page  /es/futbol/<path>         -> the matches (JSON in <script id="cx-island-data">)
* Match page   /es/futbol/<path>/<match> -> the market ids (ocMarketId + betTypeName)
* Grid API     /api/cx/sports-catalogue/v1/grid/<market id>   (headers repub / country-code: ES)
               -> every line with every bookmaker's price

Cloudflare blocks the pages for a "Chrome" fingerprint from a data centre, but not for Safari,
so the pages go with impersonate="safari". The grid API works with any fingerprint.
To be gentle with the site, the prices of a match are read at most every `refresh_minutes`
and its list of markets every 30 minutes.
"""
from __future__ import annotations

import html as htmllib
import json
import logging
import re
import time
from datetime import datetime

from ..models import CARDS, CORNERS, FOULS_COMMITTED, FOULS_WON, OVER, PLAYER, SHOTS, SHOTS_ON_TARGET, \
    TEAM, UNDER, Event, Quote
from .base import Source

log = logging.getLogger(__name__)

BASE = "https://www.oddschecker.com"
API_HEADERS = {"accept": "application/json", "content-type": "application/json",
               "repub": "ES", "country-code": "ES", "accept-language": "es-ES,es;q=0.9"}
PAGE_IMPERSONATE = "safari"

# Oddschecker bookmaker code -> our bookmaker id (models.BOOKS). Codere and bwin are left out
# (the bot reads them directly) and so is the Betfair exchange (prices before commission).
CODES = {
    "HG": "bet365", "E8": "888", "WH": "williamhill", "FS": "betfair", "DZS": "dazn", "WA": "betway",
    "LI": "leovegas", "YOS": "yosports", "MP1": "monopoly", "HJ": "versus", "MC": "marca",
    "UM": "sportium", "REB": "retabet", "LU": "luckia", "LC": "luckia", "T8": "tonybet", "LJS": "1xbet",
    "JOK": "jokerbet", "ITW": "interwetten", "OLB": "olybet", "CUS": "casumo", "PA": "paston",
    "BCN": "casinobarcelona", "G4": "casinogranmadrid",
}

# betTypeName -> (scope, stat, subject)
MARKETS = {
    "Player Shots": (PLAYER, SHOTS, None),
    "Player Shots On Target": (PLAYER, SHOTS_ON_TARGET, None),
    "Player Fouls": (PLAYER, FOULS_COMMITTED, None),
    "Player Fouls Won": (PLAYER, FOULS_WON, None),
    "Total Home Shots": (TEAM, SHOTS, "home"),
    "Total Away Shots": (TEAM, SHOTS, "away"),
    "Total Home Shots On Target": (TEAM, SHOTS_ON_TARGET, "home"),
    "Total Away Shots On Target": (TEAM, SHOTS_ON_TARGET, "away"),
    "Total Home Corners": (TEAM, CORNERS, "home"),
    "Total Away Corners": (TEAM, CORNERS, "away"),
    "Total Home Team Cards": (TEAM, CARDS, "home"),
    "Total Away Team Cards": (TEAM, CARDS, "away"),
    "Total Home Fouls": (TEAM, FOULS_COMMITTED, "home"),
    "Total Away Fouls": (TEAM, FOULS_COMMITTED, "away"),
}

_ISLAND = re.compile(r'<script id="cx-island-data" type="application/json">(.*?)</script>', re.S)
_MARKET = re.compile(r'"ocMarketId":\[0,(\d+)\],"ocBetTypeId":\[0,\d+\],"marketName":\[0,"[^"]*"\],'
                     r'"marketDisplayName":\[0,"[^"]*"\],"betTypeName":\[0,"([^"]*)"\]')
_SIDE = re.compile(r"^(.*?)\s*\b(Over|Under)$")

# kept between cycles (the sources are created again every cycle)
_markets_cache: dict = {}     # match url -> (time, {market id: betTypeName})
_prices_cache: dict = {}      # match url -> (time, [raw price tuples])


def parse_league(page: str, league_name: str = "") -> list[Event]:
    """The matches of a league page."""
    events: dict = {}
    m = _ISLAND.search(page)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return []

    def walk(o):
        if isinstance(o, dict):
            subs = o.get("subevents")
            for s in subs if isinstance(subs, list) else []:
                if not isinstance(s, dict) or s.get("type") != "MATCH" or s.get("inRunning"):
                    continue
                url = s.get("urlPath") or ""
                home, away = (s.get("homeTeam") or {}).get("name"), (s.get("awayTeam") or {}).get("name")
                if not (url and home and away and s.get("startTime")):
                    continue
                events[url] = Event(source="oddschecker", source_id=url, home=home, away=away,
                                    start=datetime.fromisoformat(s["startTime"].replace("Z", "+00:00")),
                                    league=league_name)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    return list(events.values())


def parse_markets(page: str) -> dict:
    """{market id: betTypeName} of the markets the bot uses, from a match page."""
    text = htmllib.unescape(page)
    return {mid: name for mid, name in _MARKET.findall(text) if name in MARKETS}


def parse_grid(data: dict, bet_type: str) -> list[tuple]:
    """Raw prices of one market: (source, scope, stat, subject, line, side, odds, label)."""
    scope, stat, subject = MARKETS[bet_type]
    out = []
    for bet in data.get("bets") or []:
        m = _SIDE.match((bet.get("name") or "").strip())
        line = (bet.get("line") or {}).get("absolute") or (bet.get("line") or {}).get("name")
        if not m or line is None:
            continue
        try:
            line = float(line)
        except ValueError:
            continue
        who, side = m.group(1).strip(), OVER if m.group(2) == "Over" else UNDER
        if scope == PLAYER:
            if not who:
                continue
            subj = who
        else:
            subj = subject
        for o in bet.get("odds") or []:
            src = CODES.get(o.get("bookmakerCode"))
            dec = o.get("decimal")
            if not src or o.get("status") != "ACTIVE" or not dec:
                continue
            out.append((src, scope, stat, subj, line, side, float(dec), bet_type))
    return out


class Oddschecker(Source):
    name = "oddschecker"
    group = "oddschecker"
    concurrency = 3

    def _refresh(self) -> float:
        return float((self.settings.get("oddschecker") or {}).get("refresh_minutes", 10)) * 60

    async def _page(self, path: str) -> str:
        async with self._sem:
            r = await self.client.get(BASE + path, impersonate=PAGE_IMPERSONATE,
                                      headers={"accept-language": "es-ES,es;q=0.9"}, timeout=30)
            r.raise_for_status()
            return r.text

    async def list_events(self, league: dict) -> list[Event]:
        path = league.get("oddschecker")
        if not path:
            return []
        return parse_league(await self._page(f"/es/futbol/{path.strip('/')}"), league["name"])

    async def _market_ids(self, url: str) -> dict:
        hit = _markets_cache.get(url)
        if hit and time.time() - hit[0] < 1800 and hit[1]:
            return hit[1]
        ids = parse_markets(await self._page(url))
        _markets_cache[url] = (time.time(), ids)
        return ids

    async def _raw_prices(self, url: str) -> list[tuple]:
        hit = _prices_cache.get(url)
        if hit and time.time() - hit[0] < self._refresh():
            return hit[1]
        raw: list[tuple] = []
        for mid, bet_type in (await self._market_ids(url)).items():
            try:
                data = await self.get_json(f"{BASE}/api/cx/sports-catalogue/v1/grid/{mid}",
                                           headers=API_HEADERS, timeout=30)
            except Exception as e:
                log.warning("oddschecker: market %s (%s) failed: %r", mid, bet_type, e)
                continue
            raw += parse_grid(data, bet_type)
        _prices_cache[url] = (time.time(), raw)
        return raw

    async def event_quotes(self, event: Event) -> list[Quote]:
        """One Quote per bookmaker: the source of each quote is the bookmaker (bet365, 888...)."""
        return [Quote(source=src, group=self.group, event=event, stat=stat, scope=scope, subject=subj,
                      line=line, side=side, odds=odds, label=f"oddschecker · {label}")
                for src, scope, stat, subj, line, side, odds, label in await self._raw_prices(event.source_id)]
