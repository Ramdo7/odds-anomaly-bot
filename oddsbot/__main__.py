"""CLI.

  python -m oddsbot run        # loop forever, send alerts to Telegram
  python -m oddsbot once       # one cycle, print alerts instead of sending (dry run)
  python -m oddsbot check      # can this machine reach every bookmaker?
  python -m oddsbot report     # closing-line value of past alerts
  python -m oddsbot sync       # download LaLiga history from ESPN (first time: a few minutes)
  python -m oddsbot rachas     # picks of today and tomorrow, printed (nothing sent)
  python -m oddsbot backtest   # model vs pure streak on the stored matches
  python -m oddsbot balance    # hit rate and profit of the picks already played
  python -m oddsbot calibrate  # fit the recalibration now (the bot also does it once a day)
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
from .notify import MADRID, Telegram, bet_buttons, format_alert, format_streak_alert, format_streak_list
from .runner import BotState, build_sources, run_cycle
from .storage import Store
from .streaks import StreakSettings, todays
from .tracking import format_balance, format_daily

log = logging.getLogger("oddsbot")


def espn_leagues(cfg: dict) -> list[str]:
    codes = [lg.get("espn", "esp.1") for lg in cfg.get("leagues", []) if lg.get("enabled", True)]
    return list(dict.fromkeys(codes)) or ["esp.1"]


def make_history(client, cfg: dict) -> History | None:
    st = cfg.get("streaks") or {}
    if not st.get("enabled", True):
        return None
    return History(client, cfg.get("history_db", "data/history.sqlite"), st, espn_leagues(cfg))


def run_calibration(cfg: dict, snap) -> str:
    """Backtest + recalibration, saved to data/calibration.json. Slow (minutes): run in a thread."""
    from .backtest import calibrate
    from .model import ModelSettings
    cal, text = calibrate(snap, StreakSettings.from_cfg(cfg), ModelSettings.from_cfg(cfg))
    cal.save(cfg.get("calibration_path", "data/calibration.json"))
    return text


async def calibration_loop(cfg: dict, history: History) -> None:
    """Refit the recalibration once a day with the latest matches."""
    from .calibration import Calibration
    every = (cfg.get("streaks") or {}).get("calibration_hours", 24) * 3600
    path = cfg.get("calibration_path", "data/calibration.json")
    await asyncio.sleep(120)                     # let the first cycle (and history download) go first
    while True:
        try:
            cal = Calibration.load(path)
            if cal is None or time.time() - cal.fitted_at > every:
                snap = history.snapshot()
                if len(snap.matches) > 100:
                    t0 = time.monotonic()
                    await asyncio.to_thread(run_calibration, cfg, snap)
                    log.info("recalibration done in %.0fs", time.monotonic() - t0)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("recalibration failed")
        await asyncio.sleep(3600)


def button_handler(store: Store):
    async def on_button(data: str):
        action, _, raw = data.partition(":")
        if action not in ("bet", "unbet") or not raw.isdigit():
            return "?", None
        row = store.mark_bet(int(raw), action == "bet")
        if row is None:
            return "Ese pick ya no existe", None
        if action == "bet":
            return "Apuntado en tus apuestas ✅", bet_buttons(int(raw), True)
        return "Quitado de tus apuestas", bet_buttons(int(raw), False)
    return on_button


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
        elif cmd == "/resumen":
            if store is None or not state.last_cycle:
                return ["⏳ El bot aún no ha terminado su primer ciclo."]
            midnight = datetime(today.year, today.month, today.day, tzinfo=MADRID)
            results = store.settled_between((midnight - timedelta(days=1)).timestamp(), midnight.timestamp())
            todays_picks = todays(state.picks, today, st.list_min_ev)
            alerts = [p for p in todays_picks if p.ev >= st.alert_min_ev and p.est_odds <= st.alert_max_est_odds
                      and p.best_odds <= st.alert_max_odds]
            return format_daily(today, results, len(todays_picks), alerts, store.picks_summary(),
                                st.list_min_ev, st.alert_min_ev)
        elif cmd == "/estado":
            if not state.last_cycle:
                return ["⏳ El bot aún no ha terminado su primer ciclo."]
            from .calibration import Calibration
            ago = int((datetime.now(timezone.utc) - state.last_cycle).total_seconds() // 60)
            src = ", ".join(f"{k} {v}" for k, v in sorted(state.quotes_by_source.items()))
            h = state.history_counts
            per_league = ", ".join(f"{k} {v}" for k, v in sorted((h.get("leagues") or {}).items()))
            cal = Calibration.load(cfg.get("calibration_path", "data/calibration.json"))
            cal_txt = (f"recalibrado el {datetime.fromtimestamp(cal.fitted_at, MADRID):%d/%m %H:%M}"
                       if cal else "recalibración pendiente (se hace sola, tarda unos minutos)")
            return [f"✅ Último ciclo hace {ago} min\nCuotas leídas: {src or 'ninguna'}\n"
                    f"Histórico: {h.get('with_stats', 0)} partidos ({per_league}), "
                    f"{h.get('player_rows', 0)} filas de jugador\n"
                    f"Modelo: {cal_txt}\nPicks calculados: {len(state.picks)}"]
        else:
            return ["Comandos:\n/rachas — sucesos de hoy con EV ≥ +10 %\n"
                    "/manana — sucesos de mañana\n/balance — aciertos, beneficio y CLV de los picks jugados\n"
                    "/resumen — resultados de ayer y picks de hoy\n/estado — estado del bot"]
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
        commands = asyncio.create_task(tg.poll_commands(command_handler(cfg, state, store),
                                                        button_handler(store)))
        calib = asyncio.create_task(calibration_loop(cfg, history)) if history else None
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
            if calib:
                calib.cancel()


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
    history = History(None, cfg.get("history_db", "data/history.sqlite"), cfg.get("streaks") or {},
                      espn_leagues(cfg))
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


def cmd_calibrate(cfg: dict) -> None:
    history = History(None, cfg.get("history_db", "data/history.sqlite"), cfg.get("streaks") or {},
                      espn_leagues(cfg))
    snap = history.snapshot()
    if not snap.matches:
        print("No history yet: run `python -m oddsbot sync` first.")
        return
    t0 = time.monotonic()
    print(run_calibration(cfg, snap))
    print(f"Guardado en {cfg.get('calibration_path', 'data/calibration.json')} ({time.monotonic() - t0:.0f}s)")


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
            h = History(client, ":memory:", cfg.get("streaks") or {}, espn_leagues(cfg))
            ids = await h.season_event_ids(h.leagues[0], current_season())
            info = None
            # ESPN does not sort the season list by date: probe from both ends until a played match
            for event_id in [x for pair in zip(ids, reversed(ids)) for x in pair][:120]:
                data = await h.summary(event_id, h.leagues[0])
                info = parse_summary(data) if data else None
                if info and info["completed"]:
                    break
            ok = bool(info and info["completed"] and info["teams"] and info["players"])
            for league in h.leagues[1:]:
                more = await h.season_event_ids(league, current_season())
                print(f"{'espn':8s} {'OK ' if more else 'FAIL'} {league}: {len(more)} matches this season")
            print(f"{'espn':8s} {'OK ' if ok else 'FAIL'} {h.leagues[0]}: {len(ids)} matches this season"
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
                per = Counter(e.league for e in evs)
                print(f"{src.name:8s} {ok}  [{', '.join(f'{k} {v}' for k, v in per.items())}]")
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
    p.add_argument("command", choices=["run", "once", "check", "report", "sync", "rachas", "backtest", "balance",
                                       "calibrate"])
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
    elif args.command in ("report", "balance", "calibrate"):
        {"report": cmd_report, "balance": cmd_balance, "calibrate": cmd_calibrate}[args.command](cfg)
    else:
        asyncio.run({"run": cmd_run, "once": cmd_once, "check": cmd_check, "sync": cmd_sync,
                     "rachas": cmd_rachas}[args.command](cfg))


if __name__ == "__main__":
    main()
