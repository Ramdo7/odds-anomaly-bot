"""Settle tracked picks with the ESPN result and summarise them (/balance)."""
from __future__ import annotations

import logging
import time
from datetime import datetime

from .history import Snapshot, find_match
from .models import SAVES, TEAM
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
                actual = prow.get(r["stat"])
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


def format_balance(summary: dict, list_min_ev: float, alert_min_ev: float) -> str:
    if not summary:
        return "📒 Aún no hay picks guardados. Se guardan desde que el bot está en marcha."
    first = min(s["first"] for s in summary.values())
    out = [f"📒 <b>Balance de picks</b> desde {datetime.fromtimestamp(first, MADRID):%d/%m}",
           "Apostando 1 unidad a cada pick, a la cuota que tenía cuando apareció.", ""]
    for kind, title in (("list", f"Listado /rachas (EV ≥ {list_min_ev:+.0%})"),
                        ("push", f"Avisos (EV ≥ {alert_min_ev:+.0%})")):
        s = summary.get((kind, "all"))
        if not s:
            continue
        out.append(f"<b>{title}</b>: {_line(s)}")
        groups = [("team", "Equipos"), ("player", "Jugadores")]
        groups += [(band, "Cuota " + band) for band, _ in EST_BANDS]
        for scope, label in groups:
            sub = summary.get((kind, scope))
            if sub and sub["n"]:
                out.append(f"  {label}: {_line(sub)}")
        out.append(f"  Pendientes: {s['pending']} · anulados (no jugó): {s['void']}")
        out.append("")
    out.append("ℹ️ Con menos de ~100 picks el resultado depende mucho de la suerte.")
    return "\n".join(out).strip()
