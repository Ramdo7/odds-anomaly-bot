"""Settle tracked picks with the ESPN result and summarise them (/balance)."""
from __future__ import annotations

import logging
import time
from datetime import datetime

from .history import Snapshot, find_match
from .model import player_stat
from .models import SAVES, STAT_LABELS_ES, TEAM
from .notify import MADRID
from .storage import EST_BANDS

log = logging.getLogger(__name__)


def settle_picks(store, snap: Snapshot, now: float | None = None) -> int:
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
        if r["scope"] == TEAM:
            row = snap.team_match.get((eid, r["subject_id"]))
            actual = row.get(r["stat"]) if row else None
        else:
            prow = next((p for p in snap.event_players.get(eid, []) if p["player_id"] == r["subject_id"]), None)
            if prow is None:
                actual = None                               # did not play: bookmakers void the bet
            elif r["stat"] == SAVES:
                trow = snap.team_match.get((eid, prow["team_id"]))
                actual = trow.get(SAVES) if trow else None
            else:
                actual = player_stat(prow, r["stat"])
        if actual is None:
            store.settle(r["key"], -1, None)
        else:
            store.settle(r["key"], int(actual >= threshold), int(actual))
        done += 1
    if done:
        log.info("tracking: %d picks settled", done)
    return done


def _money(x: float) -> str:
    return f"{x:+.2f}".replace(".", ",")


def _line(s: dict) -> str:
    if not s["n"]:
        return "sin picks liquidados todavía"
    return (f"{s['n']} liquidados · {s['won']} aciertos ({s['won'] / s['n']:.0%}) · "
            f"el modelo esperaba {s['p'] / s['n']:.0%} · beneficio {_money(s['profit'])} u "
            f"(ROI {s['profit'] / s['n']:+.0%})")


def _clv(s: dict) -> str | None:
    if not s.get("clv_n"):
        return None
    return (f"CLV medio {s['clv'] / s['clv_n']:+.1%} · {s['clv_pos'] / s['clv_n']:.0%} de los picks "
            f"tenían mejor cuota que la de cierre ({s['clv_n']} con cierre)").replace(".", ",")


def format_balance(summary: dict, list_min_ev: float, alert_min_ev: float) -> str:
    if not summary:
        return "📒 Aún no hay picks guardados. Se guardan desde que el bot está en marcha."
    first = min(s["first"] for s in summary.values())
    out = [f"📒 <b>Balance de picks</b> desde {datetime.fromtimestamp(first, MADRID):%d/%m}",
           "Apostando 1 unidad a cada pick, a la cuota que tenía cuando apareció.", ""]
    for kind, title in (("bet", "Tus apuestas (botón 💸 Apostado)"),
                        ("list", f"Listado /rachas (EV ≥ {list_min_ev:+.0%})"),
                        ("push", f"Avisos (EV ≥ {alert_min_ev:+.0%})")):
        s = summary.get((kind, "all"))
        if not s:
            continue
        out.append(f"<b>{title}</b>: {_line(s)}")
        if _clv(s):
            out.append(f"  📉 {_clv(s)}")
        groups = [("team", "Equipos"), ("player", "Jugadores")]
        groups += [(band, "Cuota " + band) for band, _ in EST_BANDS]
        for scope, label in groups:
            sub = summary.get((kind, scope))
            if sub and sub["n"]:
                out.append(f"  {label}: {_line(sub)}")
        out.append(f"  Pendientes: {s['pending']} · anulados (no jugó): {s['void']}")
        out.append("")
    out.append("ℹ️ Con menos de ~100 picks el resultado depende mucho de la suerte. El CLV se nota antes: "
               "si las cuotas suelen bajar después de que salga el pick, el bot encuentra valor de verdad.")
    return "\n".join(out).strip()


def format_results(rows) -> str:
    """Yesterday's settled picks, one line each."""
    lines = []
    for r in rows:
        mark = {1: "✅", 0: "❌"}.get(r["result"], "➖")
        thr = int(round(r["line"] + 0.5))
        stat = STAT_LABELS_ES.get(r["stat"], r["stat"])
        actual = f" (hizo {r['actual']})" if r["actual"] is not None else " (no jugó)"
        lines.append(f"{mark} {r['subject']} {thr}+ {stat} @ {str(round(r['odds'], 2)).replace('.', ',')}{actual}")
    return "\n".join(lines)


def format_daily(day, results, today_picks: int, today_alerts: list, summary: dict,
                 list_min_ev: float, alert_min_ev: float) -> list[str]:
    """Morning message: yesterday's results, running balance and today's picks."""
    won = sum(1 for r in results if r["result"] == 1)
    played = sum(1 for r in results if r["result"] in (0, 1))
    profit = sum((r["odds"] - 1) if r["result"] == 1 else -1.0 for r in results if r["result"] in (0, 1))
    head = f"☀️ <b>Resumen del {day:%d/%m}</b>"
    parts = [head]
    if results:
        parts.append(f"<b>Ayer</b>: {won}/{played} aciertos · beneficio {_money(profit)} u (1 u por pick)")
        parts.append(format_results(results[:30]))
        if len(results) > 30:
            parts.append(f"… y {len(results) - 30} más")
    else:
        parts.append("Ayer no hubo picks liquidados.")
    total = summary.get(("list", "all"))
    if total and total["n"]:
        parts.append(f"\n<b>Acumulado</b>: {_line(total)}")
    parts.append(f"\n<b>Hoy</b>: {today_picks} picks con EV ≥ {list_min_ev:+.0%} (escribe /rachas para verlos)")
    if today_alerts:
        parts.append(f"De ellos, {len(today_alerts)} cumplen las condiciones de aviso (EV ≥ {alert_min_ev:+.0%}):")
        for pk in today_alerts[:10]:
            parts.append(f"• {pk.subject} {pk.threshold}+ {STAT_LABELS_ES.get(pk.stat, pk.stat)} · "
                         f"{pk.home} - {pk.away} {pk.start.astimezone(MADRID):%H:%M} · EV {pk.ev:+.0%}")
    text = "\n".join(parts)
    return [text[i:i + 3900] for i in range(0, len(text), 3900)]
