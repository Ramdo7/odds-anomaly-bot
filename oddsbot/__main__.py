"""CLI.

  python -m oddsbot run        # loop forever, send alerts to Telegram
  python -m oddsbot once       # one cycle, print alerts instead of sending (dry run)
  python -m oddsbot check      # can this machine reach every bookmaker?
  python -m oddsbot report     # closing-line value of past alerts
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import time

from .config import load_config, load_dotenv
from .http import make_client
from .notify import Telegram
from .runner import build_sources, run_cycle
from .storage import Store

log = logging.getLogger("oddsbot")


async def cmd_run(cfg: dict) -> None:
    store = Store(cfg["db_path"])
    async with make_client() as client:
        tg = Telegram(client)
        if not tg.enabled:
            log.error("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing")
            return
        while True:
            started = time.monotonic()
            try:
                sent = await run_cycle(client, cfg, store, tg)
                log.info("alerts sent: %d", len(sent))
            except Exception:
                log.exception("cycle failed")
            await asyncio.sleep(max(10, cfg["poll_seconds"] - (time.monotonic() - started)))


async def cmd_once(cfg: dict) -> None:
    store = Store(cfg["db_path"])
    async with make_client() as client:
        alerts = await run_cycle(client, cfg, store, Telegram(client), dry_run=True)
        print(f"{len(alerts)} alert(s)")


async def cmd_check(cfg: dict) -> None:
    async with make_client() as client:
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
    p.add_argument("command", choices=["run", "once", "check", "report"])
    p.add_argument("--config", default="config.yaml")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("curl_cffi").setLevel(logging.WARNING)
    load_dotenv()
    cfg = load_config(args.config)
    if args.command == "report":
        cmd_report(cfg)
    else:
        asyncio.run({"run": cmd_run, "once": cmd_once, "check": cmd_check}[args.command](cfg))


if __name__ == "__main__":
    main()
