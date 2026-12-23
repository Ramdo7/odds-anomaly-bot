"""One cycle: read the bookmakers, compute the picks, track them, send what is new."""
from __future__ import annotations

import asyncio
import html
import logging
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from curl_cffi.requests import AsyncSession

from .archive import Archive
from .calibration import Calibration
from .history import History
from .matching import assign_event_keys, assign_player_keys
from .model import ModelSet, ModelSettings
from .models import PLAYER, STAT_LABELS_ES, Event, Quote
from .notify import MADRID, Telegram, bet_buttons, format_pick_alert, odds
from .sources.base import Source
from .sources.bwin import Bwin, BwinMissingKey
from .sources.codere import Codere
from .sources.oddschecker import Oddschecker
from .sources.paf import Paf
from .sources.winamax import Winamax
from .storage import Store
from .streaks import Resolver, Rules, StreakPick, StreakSettings, evaluate, gather, is_alert, todays
from .tracking import format_daily, settle_picks

log = logging.getLogger(__name__)

SOURCE_CLASSES = {"codere": Codere, "paf": Paf, "winamax": Winamax, "bwin": Bwin,
                  "oddschecker": Oddschecker}


def build_sources(client: AsyncSession, cfg: dict) -> list[Source]:
    return [cls(client, cfg) for name, cls in SOURCE_CLASSES.items() if cfg["sources"].get(name, True)]


DEFAULT_LEAGUES = [{"name": "LaLiga", "espn": "esp.1"}]


def enabled_leagues(cfg: dict) -> list[dict]:
    return [lg for lg in cfg.get("leagues") or DEFAULT_LEAGUES if lg.get("enabled", True)]


def league_codes(cfg: dict) -> dict:
    """Bookmaker league name ("Serie A") -> ESPN code ("ita.1")."""
    return {lg["name"]: lg.get("espn", "esp.1") for lg in cfg.get("leagues") or DEFAULT_LEAGUES}


async def _events_for(src: Source, cfg: dict) -> list[Event]:
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(hours=cfg["lookahead_hours"])
    out = []
    for league in enabled_leagues(cfg):
        try:
            evs = await src.list_events(league)
        except BwinMissingKey as e:
            log.warning("%s skipped: %s", src.name, e)
            return []
        except Exception as e:
            log.warning("%s: listing %s failed: %r", src.name, league["name"], e)
            continue
        out += [e for e in evs if now < e.start <= horizon]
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
    # only fetch markets for matches that at least two bookmakers list
    groups_per_key: dict = {}
    for s, evs in zip(sources, event_lists):
        for e in evs:
            groups_per_key.setdefault(e.key, set()).add(s.group)
    tasks = [_quotes_for(s, e) for s, evs in zip(sources, event_lists) for e in evs
             if len(groups_per_key[e.key]) >= 2]
    results = await asyncio.gather(*tasks)
    # suspended markets come with odds 0 or 1.00: they are not a price anyone can take
    quotes = [q for qs in results for q in qs if q.odds and q.odds > 1.0]
    assign_player_keys(quotes)
    log.info("cycle: %d events, %d quotes from %s", len(events), len(quotes),
             ", ".join(f"{s.name}={len(evs)}" for s, evs in zip(sources, event_lists)))
    return quotes


@dataclass
class BotState:
    """Shared with the Telegram command handler."""
    picks: list = field(default_factory=list)
    last_cycle: datetime | None = None
    quotes_by_source: dict = field(default_factory=dict)
    history_counts: dict = field(default_factory=dict)
    models: object = None
    models_key: tuple = ()


def get_models(cfg: dict, snap, history, state: BotState | None) -> ModelSet:
    """Rebuilt only when the history or the recalibration changes."""
    st = StreakSettings.from_cfg(cfg)
    path = cfg.get("calibration_path", "data/calibration.json")
    try:
        cal_mtime = os.path.getmtime(path) if st.calibrate else 0
    except OSError:
        cal_mtime = 0
    key = (getattr(history, "version", None), cal_mtime, id(snap))
    if state is not None and state.models is not None and state.models_key == key:
        return state.models
    models = ModelSet(snap, ModelSettings.from_cfg(cfg), Calibration.load(path) if st.calibrate else None)
    if state is not None:
        state.models, state.models_key = models, key
    return models


async def add_lineups(picks, history, minutes_before: float) -> None:
    """Mark player picks as starter / not starter once ESPN publishes the line-ups."""
    now = datetime.now(timezone.utc)
    for pk in picks:
        if pk.scope != PLAYER or pk.start - now > timedelta(minutes=minutes_before):
            continue
        lineup = await history.lineup(pk.league or "esp.1", pk.home_id, pk.away_id, pk.start)
        if lineup is not None:
            pk.lineup = bool(lineup.get(pk.subject_id, False))


async def check_pushed_lineups(store: Store, history, telegram: Telegram, minutes_before: float) -> None:
    """Warn when a player you were alerted about is not in the starting XI."""
    now = datetime.now(timezone.utc)
    for r in store.pushed_player_picks(now.timestamp(), (now + timedelta(minutes=minutes_before)).timestamp()):
        lineup = await history.lineup(r["league"] or "esp.1", r["home_id"], r["away_id"],
                                      datetime.fromtimestamp(r["kickoff"], timezone.utc))
        if lineup is None:
            continue
        if lineup.get(r["subject_id"], False):
            store.set_lineup_checked(r["rowid"], 1)
            continue
        thr = int(round(r["line"] + 0.5))
        text = (f"⚠️ <b>{html.escape(r['subject'])} NO es titular</b> en {html.escape(r['match'])}.\n"
                f"Pick avisado: {thr}+ {STAT_LABELS_ES.get(r['stat'], r['stat'])} a {odds(r['odds'])}. "
                "Si no llega a jugar, las casas anulan la apuesta; si sale desde el banquillo, cuenta "
                "pero con muchos menos minutos.")
        if await telegram.send(text):
            store.set_lineup_checked(r["rowid"], 0)


async def maybe_daily_summary(cfg: dict, store: Store, telegram: Telegram, picks) -> None:
    ds = cfg.get("daily_summary") or {}
    if not ds.get("enabled", True):
        return
    now = datetime.now(MADRID)
    today = now.date()
    if now.hour < ds.get("hour", 10) or store.get_meta("daily_summary") == today.isoformat():
        return
    rules = Rules.from_cfg(cfg)
    today_picks = todays(picks, today)
    for msg in format_daily(today, store, today_picks, [p for p in today_picks if is_alert(p, rules)]):
        await telegram.send(msg)
    store.set_meta("daily_summary", today.isoformat())


async def run_cycle(client: AsyncSession, cfg: dict, store: Store, telegram: Telegram,
                    dry_run: bool = False, history: History | None = None,
                    state: BotState | None = None, archive: Archive | None = None) -> list[StreakPick]:
    """Returns the picks pushed in this cycle (dry run: every pick, nothing sent or stored)."""
    rules = Rules.from_cfg(cfg)
    quotes = await collect(build_sources(client, cfg), cfg)
    lineup_minutes = (cfg.get("lineups") or {}).get("minutes_before", 90)
    try:
        await history.sync()
    except Exception as e:
        log.warning("history sync failed: %r", e)
    snap = history.snapshot()
    overs, unders, info = gather(quotes, Resolver(snap, rules.base, league_codes(cfg)), datetime.now(timezone.utc))
    picks = evaluate(overs, unders, info, snap, rules, get_models(cfg, snap, history, state))
    if archive is not None and not dry_run:      # every price, to replay matches later (simular)
        try:
            log.info("odds archive: %d prices changed", archive.record(overs, unders, info))
        except Exception as e:
            log.warning("odds archive failed: %r", e)
    if (cfg.get("lineups") or {}).get("enabled", True) and hasattr(history, "lineup"):
        try:
            await add_lineups(picks, history, lineup_minutes)
        except Exception as e:
            log.warning("line-ups failed: %r", e)
    benched = [p for p in picks if p.lineup is False]
    if benched:       # the line-up is out and the player does not start: the pick is gone
        picks[:] = [p for p in picks if p.lineup is not False]
        if not dry_run:
            try:
                store.mark_benched(benched)
            except Exception as e:
                log.warning("benched picks: %r", e)
        log.info("picks removed, player not starting: %s", ", ".join(p.subject for p in benched))
    log.info("picks: %d (%d out of market), %d with alert", len(picks),
             sum(p.method == "outlier" for p in picks), sum(is_alert(p, rules) for p in picks))
    if state is not None:
        state.picks = picks
        state.last_cycle = datetime.now(timezone.utc)
        state.quotes_by_source = dict(Counter(q.source for q in quotes))
        state.history_counts = history.counts()
    if dry_run:
        return list(picks)

    try:                                     # results tracking for /balance
        store.track_picks(picks, "list")
        store.update_pick_closing(getattr(picks, "prices", {}))
        settle_picks(store, snap)
    except Exception as e:
        log.warning("pick tracking failed: %r", e)

    sent = []
    for pk in picks:
        if not is_alert(pk, rules) or not store.should_push(pk):
            continue
        store.track_picks([pk], "push")
        pid = store.pick_id("list", pk)          # the button marks the same pick as in /rachas
        if await telegram.send(format_pick_alert(pk), bet_buttons(pid, store.is_bet(pid)) if pid else None):
            store.record_push(pk)
            sent.append(pk)

    if hasattr(history, "lineup"):
        try:
            await check_pushed_lineups(store, history, telegram, lineup_minutes)
        except Exception as e:
            log.warning("line-up warnings failed: %r", e)
    try:
        await maybe_daily_summary(cfg, store, telegram, picks)
    except Exception as e:
        log.warning("daily summary failed: %r", e)
    return sent
