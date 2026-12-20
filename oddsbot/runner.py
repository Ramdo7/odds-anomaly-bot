"""One polling cycle: read every source, link markets, detect, notify."""
from __future__ import annotations

import asyncio
import html
import logging
import os
from datetime import datetime, timedelta, timezone

from curl_cffi.requests import AsyncSession

from collections import Counter
from dataclasses import dataclass, field

from .calibration import Calibration
from .detector import Alert, detect
from .history import History
from .model import ModelSet, ModelSettings
from .streaks import Resolver, StreakPick, StreakSettings, compute as compute_streaks, quote_model_prob
from .tracking import format_daily, settle_picks
from .matching import assign_event_keys, assign_player_keys
from .models import PLAYER, STAT_LABELS_ES, Event, Quote
from .notify import MADRID, Telegram, bet_buttons, format_alert, format_streak_alert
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
        if not league.get("enabled", True):
            continue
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
    # suspended markets come with odds 0 or 1.00: they are not a price anyone can take
    quotes = [q for qs in results for q in qs if q.odds and q.odds > 1.0]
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
    models: object = None
    models_key: tuple = ()


def league_codes(cfg: dict) -> dict:
    """Bookmaker league name ("LaLiga") -> ESPN code ("esp.1")."""
    return {lg["name"]: lg.get("espn", "esp.1") for lg in cfg.get("leagues", [])}


def get_models(cfg: dict, snap, history: History, state: "BotState | None") -> ModelSet:
    """Team/player models are rebuilt only when the history or the calibration changes."""
    st = StreakSettings.from_cfg(cfg)
    path = cfg.get("calibration_path", "data/calibration.json")
    try:
        cal_mtime = os.path.getmtime(path) if st.calibrate else 0
    except OSError:
        cal_mtime = 0
    key = (getattr(history, "version", None), cal_mtime, id(snap))
    if state is not None and state.models is not None and state.models_key == key:
        return state.models
    calibration = Calibration.load(path) if st.calibrate else None
    models = ModelSet(snap, ModelSettings.from_cfg(cfg), calibration)
    if state is not None:
        state.models, state.models_key = models, key
    return models


def filter_anomalies(alerts: list[Alert], cfg: dict, snap, models: ModelSet | None) -> list[Alert]:
    """Keep only anomalies confirmed by 2+ other bookmakers, at sensible odds and (when the market
    can be modelled) by the model too."""
    f = cfg.get("anomaly_filters") or {}
    min_refs = f.get("min_refs", 2)
    max_odds = f.get("max_odds", 5.0)
    model_min_ev = f.get("model_min_ev", 0.05)
    res = Resolver(snap, StreakSettings.from_cfg(cfg), league_codes(cfg)) if snap is not None else None
    out = []
    for a in alerts:
        if len(a.refs) < min_refs or a.quote.odds > max_odds:
            continue
        if res is not None and models is not None:
            p = quote_model_prob(a.quote, res, models)
            if p is not None and a.quote.odds * p - 1 < model_min_ev:
                continue
        out.append(a)
    return out


async def add_lineups(picks, history: History, minutes_before: float) -> None:
    """Mark player picks as starter / not starter once ESPN publishes the line-ups."""
    now = datetime.now(timezone.utc)
    for pk in picks:
        if pk.scope != PLAYER or not pk.league or pk.start - now > timedelta(minutes=minutes_before):
            continue
        lineup = await history.lineup(pk.league, pk.home_id, pk.away_id, pk.start)
        if lineup is not None:
            pk.lineup = bool(lineup.get(pk.subject_id, False))


async def check_pushed_lineups(store: Store, history: History, telegram: Telegram, minutes_before: float) -> None:
    """Warn when a player you were alerted about is not in the starting XI."""
    now = datetime.now(timezone.utc)
    for r in store.pushed_player_picks(now.timestamp(), (now + timedelta(minutes=minutes_before)).timestamp()):
        if not r["league"]:
            continue
        lineup = await history.lineup(r["league"], r["home_id"], r["away_id"],
                                      datetime.fromtimestamp(r["kickoff"], timezone.utc))
        if lineup is None:
            continue
        if lineup.get(r["subject_id"], False):
            store.set_lineup_checked(r["rowid"], 1)
            continue
        thr = int(round(r["line"] + 0.5))
        text = (f"⚠️ <b>{html.escape(r['subject'])} NO es titular</b> en {html.escape(r['match'])}.\n"
                f"Pick avisado: {thr}+ {STAT_LABELS_ES.get(r['stat'], r['stat'])} @ {r['odds']:.2f}. "
                "Si no llega a jugar, las casas anulan la apuesta; si sale desde el banquillo, "
                "cuenta pero con muchos menos minutos.")
        if await telegram.send(text):
            store.set_lineup_checked(r["rowid"], 0)


async def maybe_daily_summary(cfg: dict, store: Store, telegram: Telegram, picks) -> None:
    hour = (cfg.get("daily_summary") or {}).get("hour", 10)
    if hour is None or not (cfg.get("daily_summary") or {}).get("enabled", True):
        return
    now = datetime.now(MADRID)
    today = now.date()
    if now.hour < hour or store.get_meta("daily_summary") == today.isoformat():
        return
    st = StreakSettings.from_cfg(cfg)
    midnight = datetime(today.year, today.month, today.day, tzinfo=MADRID)
    results = store.settled_between((midnight - timedelta(days=1)).timestamp(), midnight.timestamp())
    todays = [p for p in picks if p.local_date() == today and p.ev >= st.list_min_ev]
    alerts = [p for p in todays if p.ev >= st.alert_min_ev and p.est_odds <= st.alert_max_est_odds
              and p.best_odds <= st.alert_max_odds]
    for msg in format_daily(today, results, len(todays), alerts, store.picks_summary(),
                            st.list_min_ev, st.alert_min_ev):
        await telegram.send(msg)
    store.set_meta("daily_summary", today.isoformat())


async def run_cycle(client: AsyncSession, cfg: dict, store: Store, telegram: Telegram,
                    dry_run: bool = False, history: History | None = None,
                    state: BotState | None = None) -> list[Alert]:
    sources = build_sources(client, cfg)
    quotes = await collect(sources, cfg)
    alerts = detect(quotes, cfg["thresholds_obj"]) if cfg.get("anomalies", True) else []

    picks: list[StreakPick] = []
    st = StreakSettings.from_cfg(cfg)
    snap = models = None
    lineup_minutes = (cfg.get("lineups") or {}).get("minutes_before", 90)
    if history is not None:
        try:
            await history.sync()
        except Exception as e:
            log.warning("history sync failed: %r", e)
        snap = history.snapshot()
        models = get_models(cfg, snap, history, state) if st.method == "model" else None
        picks = compute_streaks(quotes, snap, st, datetime.now(timezone.utc), ModelSettings.from_cfg(cfg),
                                models=models, league_codes=league_codes(cfg))
        if (cfg.get("lineups") or {}).get("enabled", True) and hasattr(history, "lineup"):
            try:
                await add_lineups([p for p in picks if p.ev >= st.list_min_ev], history, lineup_minutes)
            except Exception as e:
                log.warning("line-ups failed: %r", e)
        log.info("picks (%s): %d computed, %d with EV >= %+.0f%%", st.method, len(picks),
                 sum(p.ev >= st.list_min_ev for p in picks), st.list_min_ev * 100)
    if alerts:
        alerts = filter_anomalies(alerts, cfg, snap, models)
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
            store.update_pick_closing(getattr(picks, "prices", {}))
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

    staking = cfg.get("staking") if (cfg.get("staking") or {}).get("enabled", True) else None
    for pk in picks:
        if pk.ev < st.alert_min_ev:
            break                   # picks are sorted by EV
        if pk.best_odds > st.alert_max_odds or pk.est_odds > st.alert_max_est_odds:
            continue
        if not store.should_send_streak(pk):
            continue
        store.track_picks([pk], "push")
        pid = store.pick_id("push", pk)
        if await telegram.send(format_streak_alert(pk, staking), bet_buttons(pid, False) if pid else None):
            store.record_streak(pk)

    if history is not None and hasattr(history, "lineup"):
        try:
            await check_pushed_lineups(store, history, telegram, lineup_minutes)
        except Exception as e:
            log.warning("line-up warnings failed: %r", e)
    try:
        await maybe_daily_summary(cfg, store, telegram, picks)
    except Exception as e:
        log.warning("daily summary failed: %r", e)
    return sent
