"""One polling cycle: read every source, link markets, detect, notify."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from curl_cffi.requests import AsyncSession

from .detector import Alert, detect
from .matching import assign_event_keys, assign_player_keys
from .models import Event, Quote
from .notify import Telegram, format_alert
from .sources.base import Source
from .sources.bwin import Bwin, BwinMissingKey
from .sources.codere import Codere
from .sources.paf import Paf
from .sources.winamax import Winamax
from .storage import Store

log = logging.getLogger(__name__)

SOURCE_CLASSES = {"codere": Codere, "paf": Paf, "winamax": Winamax, "bwin": Bwin}


def build_sources(client: AsyncSession, cfg: dict) -> list[Source]:
    return [cls(client, cfg) for name, cls in SOURCE_CLASSES.items()
            if cfg["sources"].get(name, True)]


async def _events_for(src: Source, cfg: dict) -> list[Event]:
    out: list[Event] = []
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(hours=cfg["lookahead_hours"])
    for league in cfg["leagues"]:
        try:
            evs = await src.list_events(league)
        except BwinMissingKey as e:
            log.warning("%s skipped: %s", src.name, e)
            return []
        except Exception as e:  # one league failing must not stop the rest
            log.warning("%s: listing %s failed: %r", src.name, league["name"], e)
            continue
        out.extend(e for e in evs if now < e.start <= horizon)
    return out


async def _quotes_for(src: Source, event: Event) -> list[Quote]:
    try:
        return await src.event_quotes(event)
    except Exception as e:
        log.warning("%s: %s - %s failed: %r", src.name, event.home, event.away, e)
        return []


async def collect(sources: list[Source], cfg: dict) -> list[Quote]:
    event_lists = await asyncio.gather(*(_events_for(s, cfg) for s in sources))
    events = [e for evs in event_lists for e in evs]
    assign_event_keys(events)
    # only fetch markets for matches that at least two bookmaker groups list
    groups_per_key: dict = {}
    for s, evs in zip(sources, event_lists):
        for e in evs:
            groups_per_key.setdefault(e.key, set()).add(s.group)
    tasks = []
    for s, evs in zip(sources, event_lists):
        for e in evs:
            if len(groups_per_key[e.key]) >= 2:
                tasks.append(_quotes_for(s, e))
    results = await asyncio.gather(*tasks)
    quotes = [q for qs in results for q in qs]
    assign_player_keys(quotes)
    log.info("cycle: %d events, %d quotes from %s", len(events), len(quotes),
             ", ".join(f"{s.name}={len(evs)}" for s, evs in zip(sources, event_lists)))
    return quotes


async def run_cycle(client: AsyncSession, cfg: dict, store: Store, telegram: Telegram,
                    dry_run: bool = False) -> list[Alert]:
    sources = build_sources(client, cfg)
    quotes = await collect(sources, cfg)
    alerts = detect(quotes, cfg["thresholds_obj"])

    # closing-line tracking for selections alerted earlier
    odds_by_key = {"|".join(str(x) for x in (*q.selection_key(), q.source)): q.odds for q in quotes}
    store.update_closing(odds_by_key, {a.key(): a.fair_p for a in alerts})

    sent = []
    for a in alerts:
        if dry_run:
            print(format_alert(a), "\n")
            sent.append(a)
            continue
        if not store.should_send(a, cfg.get("resend_hours", 12)):
            continue
        if await telegram.send(format_alert(a)):
            store.record_sent(a)
            sent.append(a)
    return sent
