"""CLI.

  python -m oddsbot run        # loop forever: picks, alerts and commands in Telegram
  python -m oddsbot rachas     # print today's and tomorrow's picks (nothing sent or stored)
  python -m oddsbot check      # can this machine reach ESPN and every bookmaker?
  python -m oddsbot sync       # download the LaLiga history from ESPN
  python -m oddsbot calibrate  # recalibrate the model now (the bot also does it once a day)
  python -m oddsbot backtest   # model vs pure streak on past matches
  python -m oddsbot balance    # euros won or lost per day
  python -m oddsbot simular    # replay finished matches with the prices that were on offer
      --momento 3 (hours before kick-off, default) | primera | cierre      --comparar (other rules)
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from .archive import Archive
from .config import load_config, load_dotenv
from .history import History
from .http import make_client
from .notify import (MADRID, Telegram, balance_buttons, bet_buttons, bet_text, format_pick_alert,
                     format_pick_list, format_pick_list_parts, list_buttons, toggle_button)
from .models import book_name
from .runner import BotState, build_sources, run_cycle
from .storage import Store
from .streaks import LEAGUE_NAMES, Rules, StreakSettings, is_alert, todays
from .tracking import format_balance, format_daily, format_details

log = logging.getLogger("oddsbot")


def make_history(client, cfg: dict) -> History:
    codes = [lg.get("espn", "esp.1") for lg in cfg["leagues"] if lg.get("enabled", True)]
    return History(client, cfg.get("history_db", "data/history.sqlite"), cfg.get("history") or {},
                   list(dict.fromkeys(codes)) or ["esp.1"])


def plain(text: str) -> str:
    return re.sub(r"</?b>", "", text)


def make_archive(cfg: dict) -> Archive:
    return Archive(cfg.get("archive_path", "data/odds_archive.sqlite"))


def simulation_text(cfg: dict, snap, moment="3", compare: bool = False, show_picks: bool = True) -> str:
    from . import simulate
    from .calibration import Calibration
    from .model import ModelSettings
    st = Rules.from_cfg(cfg)
    ms = ModelSettings.from_cfg(cfg)
    cal = Calibration.load(cfg.get("calibration_path", "data/calibration.json")) if st.base.calibrate else None
    archive = make_archive(cfg)
    picks, replayed = simulate.run(archive, snap, st, ms, cal, moment)
    text = simulate.format_report(picks, replayed, st, moment, show_picks)
    if compare and replayed:
        text += "\n\n" + simulate.compare(archive, snap, st, ms, cal, moment)
    size = archive.size()
    return text + (f"\n\nArchivo de cuotas: {size['matches']} partidos, {size['lines']} líneas, "
                   f"{size['prices']} precios guardados.")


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


def command_handler(cfg: dict, state: BotState, store: Store, history: History | None = None):
    st = Rules.from_cfg(cfg)

    async def handle(text: str) -> list[str]:
        cmd = text.split()[0].split("@")[0].lower()
        today = datetime.now(MADRID).date()
        if cmd == "/balance":
            return [(format_balance(store), balance_buttons())]
        if cmd == "/simular":
            if history is None:
                return ["No disponible."]
            text = await asyncio.to_thread(simulation_text, cfg, history.snapshot(), "3", False, False)
            return [text[i:i + 3900] for i in range(0, len(text), 3900)]
        if cmd not in ("/rachas", "/hoy", "/manana", "/mañana", "/resumen", "/estado"):
            return ["Comandos:\n/rachas — picks de hoy: cuota justa, cuota de cada casa e importe\n"
                    "/manana — picks de mañana\n/balance — ganancias y pérdidas de cada día en euros\n"
                    "/resumen — resultados de ayer y picks de hoy\n"
                    "/simular — qué habría pasado en los partidos ya jugados con las cuotas que había\n"
                    "/estado — estado del bot"]
        if not state.last_cycle:
            return ["⏳ Calculando… el primer ciclo aún no ha terminado (tarda un par de minutos)."]
        if cmd == "/estado":
            from .calibration import Calibration
            ago = int((datetime.now(timezone.utc) - state.last_cycle).total_seconds() // 60)
            src = ", ".join(f"{book_name(k)} {v}" for k, v in
                            sorted(state.quotes_by_source.items(), key=lambda kv: -kv[1]))
            cal = Calibration.load(cfg.get("calibration_path", "data/calibration.json"))
            cal_txt = (f"recalibrado el {datetime.fromtimestamp(cal.fitted_at, MADRID):%d/%m %H:%M}" if cal
                       else "recalibración pendiente (se hace sola)")
            h = state.history_counts.get("leagues") or {}
            per_league = ", ".join(f"{LEAGUE_NAMES.get(k, k)} {v}" for k, v in sorted(h.items()))
            picks_by = Counter(LEAGUE_NAMES.get(p.league, p.league) for p in state.picks)
            return [f"✅ Último ciclo hace {ago} min\nCuotas leídas: {src or 'ninguna'}\n"
                    f"Histórico: {per_league or 'vacío'}\n"
                    f"Modelo: {cal_txt}\nPicks ahora: {len(state.picks)}"
                    + (f" ({', '.join(f'{k} {v}' for k, v in picks_by.most_common())})" if picks_by else "")
                    + (f"\n⚠️ Sin cuotas desde hace horas: {', '.join(book_name(x) for x in state.sources_down)}"
                       if state.sources_down else "")]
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
        if action == "detail":                     # /balance: list every pick
            return "Aquí tienes el detalle", None, format_details(store, mine=(raw == "mine"))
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
        commands = asyncio.create_task(tg.poll_commands(command_handler(cfg, state, store, history),
                                                        button_handler(store)))
        archive = make_archive(cfg)
        calib = asyncio.create_task(calibration_loop(cfg, history))
        try:
            while True:
                started = time.monotonic()
                try:
                    sent = await run_cycle(client, cfg, store, tg, history=history, state=state, archive=archive)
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
    st = Rules.from_cfg(cfg)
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
        per = history.counts()["leagues"]
        print(f"{added} new matches in {time.monotonic() - t0:.0f}s; stored: "
              + ", ".join(f"{LEAGUE_NAMES.get(k, k)} {per.get(k, 0)}" for k in history.leagues))


async def cmd_check(cfg: dict) -> None:
    async with make_client() as client:
        try:
            from .history import current_season
            h = make_history(client, cfg)
            for code in h.leagues:
                ids = await h.season_event_ids(code, current_season())
                print(f"{'espn':8s} {'OK ' if ids else 'FAIL'} {LEAGUE_NAMES.get(code, code)}: "
                      f"{len(ids)} matches this season")
        except Exception as e:
            print(f"{'espn':8s} FAIL {e!r}")
        for src in build_sources(client, cfg):
            for league in [lg for lg in cfg["leagues"] if lg.get("enabled", True)]:
                try:
                    evs = sorted(await src.list_events(league), key=lambda e: e.start)
                    ok = f"OK  {len(evs)} upcoming"
                    if evs:
                        qs = await src.event_quotes(evs[0])
                        kinds = Counter(f"{q.scope}/{q.stat}" for q in qs)
                        ok += f", {len(qs)} prices in {evs[0].home} - {evs[0].away}: " + \
                              ", ".join(f"{k} {v}" for k, v in sorted(kinds.items()))
                        books = Counter(q.source for q in qs)
                        if len(books) > 1:          # oddschecker: prices of many bookmakers
                            ok += "\n" + " " * 25 + "casas: " + ", ".join(
                                f"{b} {n}" for b, n in books.most_common())
                    print(f"{src.name:8s} {league['name']:15s} {ok}")
                except Exception as e:
                    print(f"{src.name:8s} {league['name']:15s} FAIL {e!r}")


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


def cmd_simular(cfg: dict, moment: str, compare: bool) -> None:
    snap = _snapshot(cfg)
    if snap.matches:
        print(plain(simulation_text(cfg, snap, moment, compare)))


def cmd_balance(cfg: dict) -> None:
    print(plain(format_balance(Store(cfg["db_path"]))))


def main() -> None:
    p = argparse.ArgumentParser(prog="oddsbot")
    p.add_argument("command", choices=["run", "rachas", "check", "sync", "calibrate", "backtest", "balance",
                                       "simular"])
    p.add_argument("--momento", default="3", help="simular: hours before kick-off, 'primera' or 'cierre'")
    p.add_argument("--comparar", action="store_true", help="simular: also try other rules")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("curl_cffi").setLevel(logging.WARNING)
    load_dotenv()
    cfg = load_config(args.config)
    if args.command == "simular":
        cmd_simular(cfg, args.momento, args.comparar)
    elif args.command in ("calibrate", "backtest", "balance"):
        {"calibrate": cmd_calibrate, "backtest": cmd_backtest, "balance": cmd_balance}[args.command](cfg)
    else:
        asyncio.run({"run": cmd_run, "rachas": cmd_rachas, "check": cmd_check, "sync": cmd_sync}[args.command](cfg))


if __name__ == "__main__":
    main()
