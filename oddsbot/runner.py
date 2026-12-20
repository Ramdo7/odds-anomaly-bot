"""One polling cycle: read every source, link markets, detect, notify."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from curl_cffi.requests import AsyncSession

from collections import Counter
from dataclasses import dataclass, field

from .detector import Alert, detect
from .history import History
from .model import ModelSettings
from .streaks import StreakPick, StreakSettings, compute as compute_streaks
from .tracking import settle_picks
from .matching import assign_event_keys, assign_player_keys
from .models import Event, Quote
from .notify import Telegram, format_alert, format_streak_alert
from .sources.base import Source
from .sources.bwin import Bwin, BwinMissingKey
from .sources.codere import Codere
from .sources.e888 import E888
from .sources.paf import Paf
from .sources.winamax import Winamax
from .storage import Store

log = logging.getLogger(__name__)

SOURCE_CLASSES = {"codere": Codere, "paf": Paf, "winamax": Winamax, "bwin": Bwin, "888sport": E888}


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


@dataclass
class BotState:
    """Latest results, read by the Telegram command handler."""
    picks: list = field(default_factory=list)
    last_cycle: datetime | None = None
    quotes_by_source: dict = field(default_factory=dict)
    history_counts: dict = field(default_factory=dict)


async def run_cycle(client: AsyncSession, cfg: dict, store: Store, telegram: Telegram,
                    dry_run: bool = False, history: History | None = None,
                    state: BotState | None = None) -> list[Alert]:
    sources = build_sources(client, cfg)
    quotes = await collect(sources, cfg)
    alerts = detect(quotes, cfg["thresholds_obj"]) if cfg.get("anomalies", True) else []

    picks: list[StreakPick] = []
    st = StreakSettings.from_cfg(cfg)
    snap = None
    if history is not None:
        try:
            await history.sync()
        except Exception as e:
            log.warning("history sync failed: %r", e)
        snap = history.snapshot()
        picks = compute_streaks(quotes, snap, st, datetime.now(timezone.utc), ModelSettings.from_cfg(cfg))
        log.info("picks (%s): %d computed, %d with EV >= %+.0f%%", st.method, len(picks),
                 sum(p.ev >= st.list_min_ev for p in picks), st.list_min_ev * 100)
    if state is not None:
        state.picks = picks
        state.last_cycle = datetime.now(timezone.utc)
        state.quotes_by_source = dict(Counter(q.source for q in quotes))
        if history is not None:
            state.history_counts = history.counts()

    # closing-line tracking for selections alerted earlier
    odds_by_key = {"|".join(str(x) for x in (*q.selection_key(), q.source)): q.odds for q in quotes}
    store.update_closing(odds_by_key, {a.key(): a.fair_p for a in alerts})

    if dry_run:
        return alerts          # the caller prints them; nothing is sent or stored

    if snap is not None:       # results tracking for /balance
        try:
            store.track_picks([p for p in picks if p.ev >= st.list_min_ev], "list")
            settle_picks(store, snap)
        except Exception as e:
            log.warning("pick tracking failed: %r", e)

    sent = []
    budget = cfg.get("max_alerts_per_cycle", 10)
    for a in alerts:
        if len(sent) >= budget:
            log.warning("alert cap reached (%d); remaining alerts not sent this cycle", budget)
            break
        if not store.should_send(a, cfg.get("resend_hours", 12)):
            continue
        if await telegram.send(format_alert(a)):
            store.record_sent(a)
            sent.append(a)

    for pk in picks:
        if pk.ev < st.alert_min_ev:
            break                   # picks are sorted by EV
        if pk.best_odds > st.alert_max_odds or pk.est_odds > st.alert_max_est_odds:
            continue
        if store.should_send_streak(pk) and await telegram.send(format_streak_alert(pk)):
            store.record_streak(pk)
            store.track_picks([pk], "push")
    return sent
