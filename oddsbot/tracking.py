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


CLV_MIN = 30      # below this many picks the closing-price figures are still mostly noise


def clv_lines(c: dict) -> list[str]:
    """"📉 Cuota de cierre" lines of a balance section."""
    if not c["n"]:
        return []
    pct_ = lambda a, b: f"{100 * a / b:.0f} %"
    signed = lambda x: f"{100 * x:+.1f}".replace(".", ",").replace("-", "−") + " %"
    line = (f"📉 Cuota de cierre ({c['n']} picks): el {pct_(c['beat'], c['n'])} cerró más baja · "
            f"de media cogiste un {signed(c['avg'])} sobre el cierre")
    if c["n"] < CLV_MIN:
        line += " (aún pocos)"
    out = [line]
    names = {"model": "🎯", "outlier": "⚠️"}
    parts = [f"{names.get(k, k)} {pct_(m['beat'], m['n'])} más baja, {signed(m['avg'])} ({m['n']})"
             for k, m in sorted(c["by_method"].items()) if m["n"] >= 5]
    if len(parts) > 1:
        out.append("   " + " · ".join(parts))
    return out


def format_balance(store: Store, days_shown: int = 14) -> str:
    out = ["📒 <b>Balance</b> · ganancias y pérdidas de cada día", ""]
    out += _section("💸 Tus apuestas (botón «Apostado»)", store.daily(mine=True), days_shown)
    out += clv_lines(store.clv(mine=True))
    out.append("")
    out += _section("🤖 Todo lo que recomienda el bot", store.daily(mine=False), days_shown)
    out += clv_lines(store.clv(mine=False))
    out += ["", "ℹ️ Cada pick cuenta con su importe recomendado (10, 15 o 20 €) y la cuota a la que salió. "
                "Se actualiza solo unas horas después de cada partido.",
            "📉 Si la mayoría de picks cierran más bajos que cuando salieron, el bot coge cuotas mejores "
            "que las del final del mercado: es la primera señal de que encuentra valor de verdad "
            f"(fiable a partir de unos {CLV_MIN}-50 picks; los euros necesitan cientos)."]
    return "\n".join(out)


def result_line(r) -> str:
    mark = {1: "✅", 0: "❌"}.get(r["result"], "➖")
    stat = STAT_LABELS_ES.get(r["stat"], r["stat"])
    thr = int(round(r["line"] + 0.5))
    did = f"hizo {r['actual']}" if r["actual"] is not None else "no jugó"
    money = eur(profit(r), sign=True) if r["result"] in (0, 1) else "anulada"
    return (f"{mark} {html.escape(r['subject'])} {thr}+ {stat} ({did}) · {eur(r['stake'])} a "
            f"{odds(r['odds'])} → {money}")


def pending_line(r) -> str:
    from datetime import datetime
    from .notify import MADRID, book, kickoff
    stat = STAT_LABELS_ES.get(r["stat"], r["stat"])
    thr = int(round(r["line"] + 0.5))
    start = datetime.fromtimestamp(r["kickoff"], MADRID)
    return (f"⏳ {kickoff(start)} · {html.escape(r['match'])}\n"
            f"    {html.escape(r['subject'])} {thr}+ {stat} · {eur(r['stake'])} a {odds(r['odds'])} "
            f"({book(r['source'])})")


def format_details(store: Store, mine: bool, days_shown: int = 14) -> list[str]:
    """Every pick of /balance one by one: pending first, then the settled ones by day."""
    from datetime import datetime
    from .notify import MADRID
    title = "💸 <b>Tus apuestas</b>" if mine else "🤖 <b>Todo lo que recomienda el bot</b>"
    rows = store.rows(mine)
    if not rows:
        return [f"{title}\nTodavía nada."
                + ("\nMarca tus apuestas con el botón 💸 de /rachas o de los avisos." if mine else "")]
    pending = [r for r in rows if r["result"] is None]
    settled = [r for r in rows if r["result"] is not None]
    lines = [f"📋 {title} · detalle", ""]
    lines.append(f"<b>Pendientes de comprobar ({len(pending)})</b>" if pending else "<b>Pendientes</b>: ninguno")
    lines += [pending_line(r) for r in pending]
    by_day: dict = {}
    for r in settled:
        by_day.setdefault(datetime.fromtimestamp(r["kickoff"], MADRID).date(), []).append(r)
    if by_day:
        lines += ["", "<b>Ya comprobados</b>"]
    shown = list(by_day.items())[-days_shown:]
    for day, items in reversed(shown):
        total = sum(profit(r) for r in items)
        lines += ["", f"<b>{day:%d/%m}  {eur(total, sign=True)}</b>"]
        lines += [result_line(r) for r in items]
    if len(by_day) > days_shown:
        lines.append(f"\n… y {len(by_day) - days_shown} días anteriores")
    msgs, cur = [], ""
    for line in lines:                       # Telegram: 4096 characters per message
        if len(cur) + len(line) + 1 > 3800:
            msgs.append(cur)
            cur = f"📋 {title} · detalle (sigue)"
        cur = f"{cur}\n{line}" if cur else line
    msgs.append(cur)
    return msgs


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
