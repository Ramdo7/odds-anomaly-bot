"""CLI.

  python -m oddsbot run        # loop forever, send alerts to Telegram
  python -m oddsbot once       # one cycle, print alerts instead of sending (dry run)
  python -m oddsbot check      # can this machine reach every bookmaker?
  python -m oddsbot report     # closing-line value of past alerts
  python -m oddsbot sync       # download LaLiga history from ESPN (first time: a few minutes)
  python -m oddsbot rachas     # picks of today and tomorrow, printed (nothing sent)
  python -m oddsbot backtest   # model vs pure streak on the stored matches
  python -m oddsbot balance    # hit rate and profit of the picks already played
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from .config import load_config, load_dotenv
from .http import make_client
from .history import History
from .notify import MADRID, Telegram, format_alert, format_streak_alert, format_streak_list
from .runner import BotState, build_sources, run_cycle
from .storage import Store
from .streaks import StreakSettings, todays
from .tracking import format_balance

log = logging.getLogger("oddsbot")


def make_history(client, cfg: dict) -> History | None:
    st = cfg.get("streaks") or {}
    if not st.get("enabled", True):
        return None
    return History(client, cfg.get("history_db", "data/history.sqlite"), st)


def command_handler(cfg: dict, state: BotState, store: Store | None = None):
    st = StreakSettings.from_cfg(cfg)

    async def handle(text: str) -> list[str]:
        cmd = text.split()[0].split("@")[0].lower()
        today = datetime.now(MADRID).date()
        if cmd in ("/rachas", "/hoy"):
            day, label = today, "hoy"
        elif cmd in ("/manana", "/mañana"):
            day, label = today + timedelta(days=1), "mañana"
        elif cmd == "/balance":
            if store is None:
                return ["El seguimiento de picks no está disponible."]
            return [format_balance(store.picks_summary(), st.list_min_ev, st.alert_min_ev)]
        elif cmd == "/estado":
            if not state.last_cycle:
                return ["⏳ El bot aún no ha terminado su primer ciclo."]
            ago = int((datetime.now(timezone.utc) - state.last_cycle).total_seconds() // 60)
            src = ", ".join(f"{k} {v}" for k, v in sorted(state.quotes_by_source.items()))
            h = state.history_counts
            return [f"✅ Último ciclo hace {ago} min\nCuotas leídas: {src or 'ninguna'}\n"
                    f"Histórico: {h.get('with_stats', 0)} partidos, {h.get('player_rows', 0)} filas de jugador\n"
                    f"Rachas calculadas: {len(state.picks)}"]
        else:
            return ["Comandos:\n/rachas — sucesos de hoy con EV ≥ +10 %\n"
                    "/manana — sucesos de mañana\n/balance — aciertos y beneficio de los picks jugados\n"
                    "/estado — estado del bot"]
        if not state.last_cycle:
            return ["⏳ Calculando… el primer ciclo (y la descarga del histórico) aún no ha terminado."]
        picks = todays(state.picks, day, st.list_min_ev)
        return format_streak_list(picks, f"📊 <b>Rachas de {label}</b> (EV ≥ {st.list_min_ev:+.0%})")

    return handle


async def cmd_run(cfg: dict) -> None:
    store = Store(cfg["db_path"])
    state = BotState()
    async with make_client() as client:
        tg = Telegram(client)
        if not tg.enabled:
            log.error("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing")
            return
        history = make_history(client, cfg)
        try:
            await tg.set_commands()
        except Exception as e:
            log.warning("could not register Telegram commands: %r", e)
        commands = asyncio.create_task(tg.poll_commands(command_handler(cfg, state, store)))
        try:
            while True:
                started = time.monotonic()
                try:
                    sent = await run_cycle(client, cfg, store, tg, history=history, state=state)
                    log.info("alerts sent: %d", len(sent))
                except Exception:
                    log.exception("cycle failed")
                await asyncio.sleep(max(10, cfg["poll_seconds"] - (time.monotonic() - started)))
        finally:
            commands.cancel()


async def cmd_sync(cfg: dict) -> None:
    async with make_client() as client:
        history = make_history(client, cfg) or History(client, cfg.get("history_db", "data/history.sqlite"), {})
        t0 = time.monotonic()
        added = await history.sync(force=True)
        print(f"{added} new matches in {time.monotonic() - t0:.0f}s; totals: {history.counts()}")


async def cmd_rachas(cfg: dict) -> None:
    store = Store(cfg["db_path"])
    state = BotState()
    async with make_client() as client:
        history = make_history(client, cfg)
        await run_cycle(client, cfg, store, Telegram(client), dry_run=True, history=history, state=state)
    st = StreakSettings.from_cfg(cfg)
    today = datetime.now(MADRID).date()
    for day, label in ((today, "hoy"), (today + timedelta(days=1), "mañana")):
        for msg in format_streak_list(todays(state.picks, day, st.list_min_ev),
                                      f"Picks de {label} (EV >= {st.list_min_ev:+.0%})"):
            print(re.sub(r"</?b>", "", msg), "\n")
    strong = [p for p in state.picks if p.ev >= st.alert_min_ev and p.best_odds <= st.alert_max_odds
              and p.est_odds <= st.alert_max_est_odds]
    for pk in strong:
        print(re.sub(r"</?b>", "", format_streak_alert(pk)), "\n")
    print(f"{len(state.picks)} picks computed ({st.method}); {len(strong)} would be pushed "
          f"(EV >= {st.alert_min_ev:+.0%})")


def cmd_backtest(cfg: dict, tune: bool = False) -> None:
    from .backtest import format_report, run, tune as tune_model
    from .model import ModelSettings
    history = History(None, cfg.get("history_db", "data/history.sqlite"), cfg.get("streaks") or {})
    snap = history.snapshot()
    if not snap.matches:
        print("No history yet: run `python -m oddsbot sync` first.")
        return
    t0 = time.monotonic()
    if tune:
        print(tune_model(snap, StreakSettings.from_cfg(cfg), ModelSettings.from_cfg(cfg)))
    else:
        print(format_report(run(snap, StreakSettings.from_cfg(cfg), ModelSettings.from_cfg(cfg))))
    print(f"({time.monotonic() - t0:.0f}s)")


def cmd_balance(cfg: dict) -> None:
    st = StreakSettings.from_cfg(cfg)
    print(re.sub(r"</?b>", "", format_balance(Store(cfg["db_path"]).picks_summary(),
                                               st.list_min_ev, st.alert_min_ev)))


async def cmd_once(cfg: dict, show: int = 15) -> None:
    """One cycle without sending: summary + the strongest alerts as plain text."""
    store = Store(cfg["db_path"])
    async with make_client() as client:
        alerts = await run_cycle(client, cfg, store, Telegram(client), dry_run=True)
    for a in alerts[:show]:
        print(re.sub(r"</?b>", "", format_alert(a)), "\n")
    by_level = Counter(a.level for a in alerts)
    by_stat = Counter((a.quote.stat, a.quote.scope) for a in alerts)
    by_source = Counter(a.quote.source for a in alerts)
    print(f"{len(alerts)} alert(s): " + ", ".join(f"{k}={v}" for k, v in by_level.items()))
    print("  by market: " + ", ".join(f"{s}/{sc}={v}" for (s, sc), v in by_stat.most_common()))
    print("  by bookmaker: " + ", ".join(f"{k}={v}" for k, v in by_source.most_common()))
    print(f"  (the bot sends at most {cfg.get('max_alerts_per_cycle', 10)} per cycle)")


async def cmd_check(cfg: dict) -> None:
    async with make_client() as client:
        try:
            from .history import current_season, parse_summary
            h = History(client, ":memory:", cfg.get("streaks") or {})
            ids = await h.season_event_ids(current_season())
            info = None
            # ESPN does not sort the season list by date: probe from both ends until a played match
            for event_id in [x for pair in zip(ids, reversed(ids)) for x in pair][:120]:
                data = await h.summary(event_id)
                info = parse_summary(data) if data else None
                if info and info["completed"]:
                    break
            ok = bool(info and info["completed"] and info["teams"] and info["players"])
            print(f"{'espn':8s} {'OK ' if ok else 'FAIL'} {len(ids)} matches this season"
                  + (f", e.g. {info['home_name']} - {info['away_name']}: {len(info['players'])} players"
                     if ok else ""))
        except Exception as e:
            print(f"{'espn':8s} FAIL {e!r}")
        for src in build_sources(client, cfg):
            try:
                evs = []
                for league in cfg["leagues"]:
                    evs += await src.list_events(league)
                evs.sort(key=lambda e: e.start)
                ok = f"OK  {len(evs)} upcoming events"
                if evs:
                    n = len(await src.event_quotes(evs[0]))
                    ok += f", {n} quotes in {evs[0].home} - {evs[0].away}"
                print(f"{src.name:8s} {ok}")
            except Exception as e:
                print(f"{src.name:8s} FAIL {e!r}")


def cmd_report(cfg: dict) -> None:
    rows = Store(cfg["db_path"]).report()
    if not rows:
        print("No finished alerts yet.")
        return
    clv = []
    for r in rows:
        line = (f"{r['match']:<32} {r['source']:<8} {r['subject'][:22]:<22} {r['stat']:<16} "
                f"{r['line']:>5} {r['side']:<5} took {r['odds']:.2f}")
        if r["close_odds"]:
            c = r["odds"] / r["close_odds"] - 1
            clv.append(c)
            line += f" close {r['close_odds']:.2f} CLV {c:+.1%}"
        print(line)
    if clv:
        print(f"\nAverage CLV over {len(clv)} alerts: {sum(clv) / len(clv):+.1%}")


def main() -> None:
    p = argparse.ArgumentParser(prog="oddsbot")
    p.add_argument("command", choices=["run", "once", "check", "report", "sync", "rachas", "backtest", "balance"])
    p.add_argument("--config", default="config.yaml")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--tune", action="store_true", help="backtest: try several model settings")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("curl_cffi").setLevel(logging.WARNING)
    load_dotenv()
    cfg = load_config(args.config)
    if args.command == "backtest":
        cmd_backtest(cfg, args.tune)
    elif args.command in ("report", "balance"):
        {"report": cmd_report, "balance": cmd_balance}[args.command](cfg)
    else:
        asyncio.run({"run": cmd_run, "once": cmd_once, "check": cmd_check, "sync": cmd_sync,
                     "rachas": cmd_rachas}[args.command](cfg))


if __name__ == "__main__":
    main()
