"""Settle picks with the ESPN result; /balance and the morning summary, in euros."""
from __future__ import annotations

import html
import logging
import time
from datetime import timedelta

from .history import Snapshot, find_match
from .models import STAT_LABELS_ES, TEAM
from .notify import eur, format_pick_list, odds
from .storage import Store, profit

log = logging.getLogger(__name__)


def actual_count(snap: Snapshot, event_id: int, scope: str, subject_id: int, stat: str) -> int | None:
    """What a team / player did in a finished match; None if the player did not play."""
    if scope == TEAM:
        row = snap.team_match.get((event_id, subject_id))
        return row.get(stat) if row else None
    prow = next((p for p in snap.event_players.get(event_id, []) if p["player_id"] == subject_id), None)
    return prow.get(stat) if prow else None


def settle_picks(store: Store, snap: Snapshot, now: float | None = None) -> int:
    """Settle every finished pick whose match is already in the history. Returns how many."""
    now = now or time.time()
    done = 0
    for r in store.unsettled(before=now - 2 * 3600):
        eid = find_match(snap, r["home_id"], r["away_id"], r["kickoff"])
        if eid is None:
            if now - r["kickoff"] > 5 * 86400:           # postponed or never published
                store.settle(r["key"], -1, None)
                done += 1
            continue
        threshold = int(round(r["line"] + 0.5))
        actual = actual_count(snap, eid, r["scope"], r["subject_id"], r["stat"])
        if actual is None:                                      # did not play: bookmakers void the bet
            store.settle(r["key"], -1, None)
        else:
            store.settle(r["key"], int(actual >= threshold), int(actual))
        done += 1
    if done:
        log.info("tracking: %d picks settled", done)
    return done


def _day_line(day, d: dict) -> str:
    n = d["won"] + d["lost"]
    detail = f"{n} apuesta{'s' if n != 1 else ''}: {d['won']} ✅ {d['lost']} ❌"
    if d["void"]:
        detail += f" · {d['void']} anulada{'s' if d['void'] != 1 else ''}"
    return f"{day:%d/%m}  <b>{eur(d['profit'], sign=True)}</b>  ({detail})"


def _section(title: str, data: dict, days_shown: int) -> list[str]:
    out = [f"<b>{title}</b>"]
    days = data["days"]
    if not days and not data["pending"]["n"]:
        return out + ["Todavía nada."]
    for day, d in list(days.items())[-days_shown:]:
        out.append(_day_line(day, d))
    if len(days) > days_shown:
        out.append(f"… y {len(days) - days_shown} días anteriores")
    total = sum(d["profit"] for d in days.values())
    staked = sum(d["staked"] for d in days.values())
    if days:
        out.append(f"Total: <b>{eur(total, sign=True)}</b> (apostado {eur(staked)})")
    p = data["pending"]
    if p["n"]:
        out.append(f"Pendientes: {p['n']} ({eur(p['staked'])} en juego)")
    return out


def format_balance(store: Store, days_shown: int = 14) -> str:
    out = ["📒 <b>Balance</b> · ganancias y pérdidas de cada día", ""]
    out += _section("💸 Tus apuestas (botón «Apostado»)", store.daily(mine=True), days_shown)
    out.append("")
    out += _section("🤖 Todo lo que recomienda el bot", store.daily(mine=False), days_shown)
    out += ["", "ℹ️ Cada pick cuenta con su importe recomendado (10, 15 o 20 €) y la cuota a la que salió. "
                "Se actualiza solo unas horas después de cada partido."]
    return "\n".join(out)


def result_line(r) -> str:
    mark = {1: "✅", 0: "❌"}.get(r["result"], "➖")
    stat = STAT_LABELS_ES.get(r["stat"], r["stat"])
    thr = int(round(r["line"] + 0.5))
    did = f"hizo {r['actual']}" if r["actual"] is not None else "no jugó"
    money = eur(profit(r), sign=True) if r["result"] in (0, 1) else "anulada"
    return (f"{mark} {html.escape(r['subject'])} {thr}+ {stat} ({did}) · {eur(r['stake'])} a "
            f"{odds(r['odds'])} → {money}")


def format_daily(today, store: Store, picks_today: list, alerts_today: list) -> list[str]:
    """Morning message: yesterday in euros, then today's picks."""
    yesterday = today - timedelta(days=1)
    out = [f"☀️ <b>Resumen del {today:%d/%m}</b>"]
    for mine, title in ((True, "Tus apuestas de ayer"), (False, "Todo lo recomendado ayer")):
        rows = store.settled_on(yesterday, mine)
        if not rows:
            continue
        total = sum(profit(r) for r in rows)
        out.append(f"\n<b>{title}: {eur(total, sign=True)}</b>")
        out += [result_line(r) for r in rows[:25]]
        if len(rows) > 25:
            out.append(f"… y {len(rows) - 25} más")
    if len(out) == 1:
        out.append("\nAyer no hubo picks terminados.")
    out.append(f"\n<b>Hoy</b>: {len(picks_today)} picks ({len(alerts_today)} con aviso). "
               "Abajo la lista; /balance para el acumulado.")
    msgs = ["\n".join(out)]
    if picks_today:
        msgs += format_pick_list(picks_today, "📋 <b>Picks de hoy</b>")
    return msgs
