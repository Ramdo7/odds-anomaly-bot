"""Telegram messages (Spanish)."""
from __future__ import annotations

import html
import logging
import os
from zoneinfo import ZoneInfo

from curl_cffi.requests import AsyncSession

from .detector import ERROR, Alert
from .models import MATCH, PLAYER, STAT_LABELS_ES, UNDER

log = logging.getLogger(__name__)
MADRID = ZoneInfo("Europe/Madrid")

SOURCE_NAMES = {"codere": "Codere", "paf": "Paf", "winamax": "Winamax", "bwin": "bwin"}
GROUP_NAMES = {"codere": "Codere/Sportium", "kambi": "Paf", "winamax": "Winamax", "bwin": "bwin"}


def selection_text(a: Alert) -> str:
    q = a.quote
    stat = STAT_LABELS_ES.get(q.stat, q.stat)
    if q.side == UNDER:
        cond = f"menos de {q.line:g} {stat}"
    elif q.line % 1 == 0.5:
        cond = f"{q.threshold}+ {stat}"
    else:
        cond = f"más de {q.line:g} {stat}"
    if q.scope == PLAYER:
        who = q.subject
    elif q.scope == MATCH:
        who = "Partido"
    else:
        who = q.event.home if q.subject == "home" else q.event.away
    return f"{who} — {cond}"


def format_alert(a: Alert) -> str:
    q = a.quote
    head = "🔴 <b>ERROR PROBABLE</b>" if a.level == ERROR else "🟢 <b>VALOR</b>"
    kickoff = q.event.start.astimezone(MADRID).strftime("%d/%m %H:%M")
    src = SOURCE_NAMES.get(q.source, q.source)
    if q.source == "codere":
        src += " (seguramente también Sportium y Marcaapuestas)"
    refs = []
    for g, p in sorted(a.refs.items(), key=lambda kv: kv[0]):
        price = a.ref_prices.get(g)
        txt = f"{GROUP_NAMES.get(g, g)}: justa {1 / p:.2f}"
        if price:
            txt += f" (paga {price:.2f})"
        refs.append(txt)
    lines = [
        f"{head} · EV {a.ev:+.0%}",
        f"⚽ {html.escape(q.event.home)} - {html.escape(q.event.away)} · {kickoff}",
        f"🎯 {html.escape(selection_text(a))}",
        f"💰 Cuota <b>{q.odds:.2f}</b> en {html.escape(src)}",
        f"📐 Cuota justa {a.fair_odds:.2f} ({a.fair_p:.0%}) según {len(a.refs)} fuente(s)",
        "📊 " + " · ".join(html.escape(r) for r in refs),
    ]
    if a.level == ERROR:
        lines.append("⚠️ Diferencia muy grande: riesgo de anulación por error palpable.")
    return "\n".join(lines)


class Telegram:
    def __init__(self, client: AsyncSession):
        self.client = client
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    async def send(self, text: str) -> bool:
        if not self.enabled:
            log.warning("Telegram not configured; message not sent")
            return False
        r = await self.client.post(
            f"https://api.telegram.org/bot{self.token}/sendMessage",
            json={"chat_id": self.chat_id, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": True})
        if r.status_code != 200:
            log.error("Telegram error %s: %s", r.status_code, r.text[:200])
            return False
        return True
