"""CLI.

  python -m oddsbot run        # loop forever: picks, alerts and commands in Telegram
  python -m oddsbot rachas     # print today's and tomorrow's picks (nothing sent or stored)
  python -m oddsbot check      # can this machine reach ESPN and every bookmaker?
  python -m oddsbot sync       # download the LaLiga history from ESPN
  python -m oddsbot calibrate  # recalibrate the model now (the bot also does it once a day)
  python -m oddsbot backtest   # model vs pure streak on past matches
  python -m oddsbot balance    # euros won or lost per day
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
from .history import History
from .http import make_client
from .notify import (MADRID, Telegram, bet_buttons, bet_text, format_pick_alert, format_pick_list,
                     format_pick_list_parts, list_buttons, toggle_button)
from .runner import BotState, build_sources, run_cycle
from .storage import Store
from .streaks import StreakSettings, is_alert, todays
from .tracking import format_balance, format_daily

log = logging.getLogger("oddsbot")


def make_history(client, cfg: dict) -> History:
    return History(client, cfg.get("history_db", "data/history.sqlite"), cfg.get("history") or {},
                   [cfg["league"].get("espn", "esp.1")])


def plain(text: str) -> str:
    return re.sub(r"</?b>", "", text)


def run_calibration(cfg: dict, snap) -> str:
    """Backtest + recalibration, saved to data/calibration.json. Takes a couple of minutes."""
    from .backtest import calibrate
    from .model import ModelSettings
    cal, text = calibrate(snap, StreakSettings.from_cfg(cfg), ModelSettings.from_cfg(cfg))
    cal.save(cfg.get("calibration_path", "data/calibration.json"))
    return text


async def calibration_loop(cfg: dict, history: History) -> None:
    """Refit the recalibration once a day with the latest matches."""
    from .calibration import Calibration
    path = cfg.get("calibration_path", "data/calibration.json")
    await asyncio.sleep(120)
    while True:
        try:
            cal = Calibration.load(path)
            if cal is None or time.time() - cal.fitted_at > 24 * 3600:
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


def command_handler(cfg: dict, state: BotState, store: Store):
    st = StreakSettings.from_cfg(cfg)

    async def handle(text: str) -> list[str]:
        cmd = text.split()[0].split("@")[0].lower()
        today = datetime.now(MADRID).date()
        if cmd == "/balance":
            return [format_balance(store)]
        if cmd not in ("/rachas", "/hoy", "/manana", "/mañana", "/resumen", "/estado"):
            return ["Comandos:\n/rachas — picks de hoy: cuota justa, cuota de cada casa e importe\n"
                    "/manana — picks de mañana\n/balance — ganancias y pérdidas de cada día en euros\n"
                    "/resumen — resultados de ayer y picks de hoy\n/estado — estado del bot"]
        if not state.last_cycle:
            return ["⏳ Calculando… el primer ciclo aún no ha terminado (tarda un par de minutos)."]
        if cmd == "/estado":
            from .calibration import Calibration
            ago = int((datetime.now(timezone.utc) - state.last_cycle).total_seconds() // 60)
            src = ", ".join(f"{k} {v}" for k, v in sorted(state.quotes_by_source.items()))
            cal = Calibration.load(cfg.get("calibration_path", "data/calibration.json"))
            cal_txt = (f"recalibrado el {datetime.fromtimestamp(cal.fitted_at, MADRID):%d/%m %H:%M}" if cal
                       else "recalibración pendiente (se hace sola)")
            h = state.history_counts
            return [f"✅ Último ciclo hace {ago} min\nCuotas leídas: {src or 'ninguna'}\n"
                    f"Histórico: {(h.get('leagues') or {}).get('esp.1', h.get('with_stats', 0))} partidos de LaLiga\n"
                    f"Modelo: {cal_txt}\nPicks ahora: {len(state.picks)}"]
        if cmd == "/resumen":
            today_picks = todays(state.picks, today)
            return format_daily(today, store, today_picks, [p for p in today_picks if is_alert(p, st)])
        day, label = (today, "hoy") if cmd in ("/rachas", "/hoy") else (today + timedelta(days=1), "mañana")
        out = []
        for text, picks in format_pick_list_parts(todays(state.picks, day), f"📋 <b>Picks de {label}</b>"):
            items = []
            for pk in picks:
                pid = store.pick_id("list", pk)
                items.append((pk.number, bet_text(pk), pid, store.is_bet(pid)))
            out.append((text, list_buttons(items)))
        return out

    return handle


def button_handler(store: Store):
    async def on_button(data: str, keyboard: list | None = None):
        action, _, raw = data.partition(":")
        if action not in ("bet", "unbet") or not raw.isdigit():
            return "?", None
        row = store.mark_bet(int(raw), action == "bet")
        if row is None:
            return "Ese pick ya no existe", None
        buttons = toggle_button(keyboard, data) if keyboard else bet_buttons(int(raw), action == "bet")
        if action == "bet":
            return f"Apuntado: {row['stake']:g} € a {row['odds']:.2f} ✅", buttons
        return "Quitado de tus apuestas", buttons
    return on_button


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
        commands = asyncio.create_task(tg.poll_commands(command_handler(cfg, state, store), button_handler(store)))
        calib = asyncio.create_task(calibration_loop(cfg, history))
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
            calib.cancel()


async def cmd_rachas(cfg: dict) -> None:
    state = BotState()
    async with make_client() as client:
        await run_cycle(client, cfg, Store(cfg["db_path"]), Telegram(client), dry_run=True,
                        history=make_history(client, cfg), state=state)
    st = StreakSettings.from_cfg(cfg)
    today = datetime.now(MADRID).date()
    for day, label in ((today, "hoy"), (today + timedelta(days=1), "mañana")):
        for msg in format_pick_list(todays(state.picks, day), f"Picks de {label}"):
            print(plain(msg), "\n")
    alerts = [p for p in state.picks if is_alert(p, st)]
    for pk in alerts:
        print(plain(format_pick_alert(pk)), "\n")
    print(f"{len(state.picks)} picks ({sum(p.method == 'outlier' for p in state.picks)} out of market); "
          f"{len(alerts)} would be sent as alerts")


async def cmd_sync(cfg: dict) -> None:
    async with make_client() as client:
        history = make_history(client, cfg)
        t0 = time.monotonic()
        added = await history.sync(force=True)
        print(f"{added} new matches in {time.monotonic() - t0:.0f}s; LaLiga matches stored: "
              f"{history.counts()['leagues'].get('esp.1', 0)}")


async def cmd_check(cfg: dict) -> None:
    async with make_client() as client:
        try:
            from .history import current_season
            h = make_history(client, cfg)
            ids = await h.season_event_ids(h.leagues[0], current_season())
            print(f"{'espn':8s} {'OK ' if ids else 'FAIL'} {len(ids)} LaLiga matches this season")
        except Exception as e:
            print(f"{'espn':8s} FAIL {e!r}")
        for src in build_sources(client, cfg):
            try:
                evs = sorted(await src.list_events(cfg["league"]), key=lambda e: e.start)
                ok = f"OK  {len(evs)} upcoming matches"
                if evs:
                    qs = await src.event_quotes(evs[0])
                    kinds = Counter(f"{q.scope}/{q.stat}" for q in qs)
                    ok += f", {len(qs)} prices in {evs[0].home} - {evs[0].away}: " + \
                          ", ".join(f"{k} {v}" for k, v in sorted(kinds.items()))
                print(f"{src.name:8s} {ok}")
            except Exception as e:
                print(f"{src.name:8s} FAIL {e!r}")


def _snapshot(cfg: dict):
    history = make_history(None, cfg)
    snap = history.snapshot()
    if not snap.matches:
        print("No history yet: run `python -m oddsbot sync` first.")
    return snap


def cmd_calibrate(cfg: dict) -> None:
    snap = _snapshot(cfg)
    if snap.matches:
        t0 = time.monotonic()
        print(run_calibration(cfg, snap))
        print(f"Guardado en {cfg.get('calibration_path', 'data/calibration.json')} ({time.monotonic() - t0:.0f}s)")


def cmd_backtest(cfg: dict) -> None:
    from .backtest import format_report, run
    from .model import ModelSettings
    snap = _snapshot(cfg)
    if snap.matches:
        print(format_report(run(snap, StreakSettings.from_cfg(cfg), ModelSettings.from_cfg(cfg))))


def cmd_balance(cfg: dict) -> None:
    print(plain(format_balance(Store(cfg["db_path"]))))


def main() -> None:
    p = argparse.ArgumentParser(prog="oddsbot")
    p.add_argument("command", choices=["run", "rachas", "check", "sync", "calibrate", "backtest", "balance"])
    p.add_argument("--config", default="config.yaml")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("curl_cffi").setLevel(logging.WARNING)
    load_dotenv()
    cfg = load_config(args.config)
    if args.command in ("calibrate", "backtest", "balance"):
        {"calibrate": cmd_calibrate, "backtest": cmd_backtest, "balance": cmd_balance}[args.command](cfg)
    else:
        asyncio.run({"run": cmd_run, "rachas": cmd_rachas, "check": cmd_check, "sync": cmd_sync}[args.command](cfg))


if __name__ == "__main__":
    main()
