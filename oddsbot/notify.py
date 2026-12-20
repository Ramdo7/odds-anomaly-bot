"""Telegram messages (Spanish)."""
from __future__ import annotations

import asyncio
import html
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from curl_cffi.requests import AsyncSession

from .models import PLAYER, STAT_LABELS_ES

log = logging.getLogger(__name__)
MADRID = ZoneInfo("Europe/Madrid")
SOURCE_NAMES = {"codere": "Codere", "paf": "Paf", "winamax": "Winamax", "bwin": "bwin"}
DAYS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


def odds(x: float) -> str:
    """1.7 -> '1,70'"""
    return f"{x:.2f}".replace(".", ",")


def eur(x: float, sign: bool = False) -> str:
    """15 -> '15 €', 23.5 -> '23,50 €'; sign=True -> '+23,50 €' / '−10 €'"""
    txt = f"{abs(x):.2f}".replace(".", ",").removesuffix(",00")
    if sign:
        return f"{'+' if x >= 0 else '−'}{txt} €"
    return f"{txt} €"


def pct(x: float) -> str:
    return f"{x:+.0%}".replace("%", " %")


def kickoff(dt: datetime) -> str:
    local = dt.astimezone(MADRID)
    return f"{DAYS[local.weekday()]} {local:%d/%m %H:%M}"


def bet_text(pk) -> str:
    """'Real Betis 14+ remates' / 'Oyarzabal 1+ remates a puerta'"""
    return f"{pk.subject} {pk.threshold}+ {STAT_LABELS_ES.get(pk.stat, pk.stat)}"


def book(source: str) -> str:
    return SOURCE_NAMES.get(source, source)


def others_text(pk) -> str:
    return " · ".join(f"{book(s)} {odds(o)}" for s, o in sorted(pk.other_odds.items(), key=lambda kv: -kv[1]))


def lineup_text(pk) -> str:
    if pk.scope != PLAYER:
        return ""
    if pk.lineup is True:
        return "✅ Titular"
    if pk.lineup is False:
        return "🪑 NO es titular (si no juega, la apuesta se anula)"
    return ""


def format_pick_alert(pk) -> str:
    """Automatic Telegram alert for one pick."""
    outlier = pk.method == "outlier"
    head = "⚠️ <b>CUOTA FUERA DE MERCADO</b>" if outlier else "🎯 <b>PICK</b>"
    lines = [
        f"{head} · EV {pct(pk.ev)}",
        f"<b>{html.escape(bet_text(pk))}</b>",
        f"⚽ {html.escape(pk.home)} - {html.escape(pk.away)} · {kickoff(pk.start)}",
    ]
    if lineup_text(pk):
        lines.append(lineup_text(pk))
    lines.append(f"💰 Apuesta <b>{eur(pk.stake)}</b> en {book(pk.best_source)} a <b>{odds(pk.best_odds)}</b>")
    if outlier:
        lines.append(f"📐 Cuota justa según las otras casas: <b>{odds(pk.est_odds)}</b>")
        if pk.p_model:
            lines.append(f"🧮 Según el modelo: {odds(1 / pk.p_model)}")
    else:
        lines.append(f"📐 Cuota justa según el modelo: <b>{odds(pk.est_odds)}</b>")
    if pk.other_odds:
        lines.append(f"📊 Otras casas: {html.escape(others_text(pk))}")
    if pk.n:
        exp = f" · media esperada {pk.expected:.1f}".replace(".", ",") if pk.expected else ""
        lines.append(f"📈 Racha: {pk.hits}/{pk.n} ({pk.run} seguidos){exp}")
    return "\n".join(lines)


def _split(blocks: list[list[str]], header: str, limit: int = 3800) -> list[str]:
    """blocks: [match title, pick, pick, ...]; long lists go into several messages (Telegram: 4096)."""
    msgs, cur = [], header
    for block in blocks:
        title, rows = block[0], block[1:]
        part = "\n\n" + title
        for row in rows:
            if len(cur) + len(part) + len(row) + 1 > limit:
                if part != "\n\n" + title:
                    cur += part
                msgs.append(cur)
                cur, part = header + " (sigue)", "\n\n" + title + " (sigue)"
            part += "\n" + row
        cur += part
    msgs.append(cur)
    return msgs


def format_pick_list(picks: list, title: str) -> list[str]:
    """/rachas: grouped by match; every pick shows fair odds vs each bookmaker and the stake."""
    if not picks:
        return [f"{title}\nNo hay picks que cumplan los filtros."]
    by_match: dict = {}
    for pk in sorted(picks, key=lambda x: (x.start, x.match_id, -x.ev)):
        by_match.setdefault(pk.match_id, []).append(pk)
    blocks = []
    for items in by_match.values():
        first = items[0]
        rows = [f"⚽ <b>{html.escape(first.home)} - {html.escape(first.away)}</b> · "
                f"{first.start.astimezone(MADRID):%H:%M}"]
        for pk in items:
            icon = "⚠️" if pk.method == "outlier" else "🎯"
            mark = {True: " ✅", False: " 🪑"}.get(pk.lineup, "") if pk.scope == PLAYER else ""
            who = "otras casas" if pk.method == "outlier" else "modelo"
            rest = f" (resto: {others_text(pk)})" if pk.other_odds else " (solo esta casa)"
            streak = f" · racha {pk.hits}/{pk.n}" if pk.n else ""
            rows.append(f"{icon} <b>{html.escape(bet_text(pk))}</b>{mark}\n"
                        f"    Justa {odds(pk.est_odds)} ({who}) → <b>{book(pk.best_source)} {odds(pk.best_odds)}</b>"
                        f"{html.escape(rest)}\n"
                        f"    EV {pct(pk.ev)} · apuesta <b>{eur(pk.stake)}</b>{streak}")
        blocks.append(rows)
    n_out = sum(p.method == "outlier" for p in picks)
    header = (f"{title} — {len(picks) - n_out} picks del modelo"
              + (f" y {n_out} cuotas fuera de mercado" if n_out else "")
              + "\n🎯 pick del modelo · ⚠️ cuota fuera de mercado")
    return _split(blocks, header)


def keyboard(buttons: list) -> dict:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}


def bet_buttons(pick_id: int, bet: bool) -> list:
    if bet:
        return [[("✅ Apostado · tocar para deshacer", f"unbet:{pick_id}")]]
    return [[("💸 Apostado", f"bet:{pick_id}")]]


class Telegram:
    def __init__(self, client: AsyncSession):
        self.client = client
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def _url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"

    async def send(self, text: str, buttons: list | None = None):
        """Send a message; returns its message id (truthy) or False. buttons: [[(text, data)], ...]"""
        if not self.enabled:
            log.warning("Telegram not configured; message not sent")
            return False
        body = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if buttons:
            body["reply_markup"] = keyboard(buttons)
        r = await self.client.post(self._url("sendMessage"), json=body)
        if r.status_code != 200:
            log.error("Telegram error %s: %s", r.status_code, r.text[:200])
            return False
        try:
            return r.json()["result"]["message_id"]
        except Exception:
            return True

    async def edit_buttons(self, message_id: int, buttons: list) -> None:
        await self.client.post(self._url("editMessageReplyMarkup"), json={
            "chat_id": self.chat_id, "message_id": message_id, "reply_markup": keyboard(buttons)})

    async def answer_callback(self, callback_id: str, text: str) -> None:
        await self.client.post(self._url("answerCallbackQuery"), json={"callback_query_id": callback_id,
                                                                       "text": text})

    async def set_commands(self) -> None:
        await self.client.post(f"https://api.telegram.org/bot{self.token}/setMyCommands", json={
            "commands": [
                {"command": "rachas", "description": "Picks de hoy: cuota justa, cuota de cada casa e importe"},
                {"command": "manana", "description": "Picks de mañana"},
                {"command": "balance", "description": "Ganancias y pérdidas de cada día en euros"},
                {"command": "resumen", "description": "Resultados de ayer y picks de hoy"},
                {"command": "estado", "description": "Estado del bot"},
            ]})

    async def poll_commands(self, handler, on_button=None) -> None:
        """Long-poll getUpdates forever: commands from our own chat go to handler(text),
        button presses to on_button(data) -> (short answer, new buttons or None)."""
        offset = None
        while True:
            try:
                params = {"timeout": 25, "allowed_updates": '["message","callback_query"]'}
                if offset is not None:
                    params["offset"] = offset
                r = await self.client.get(f"https://api.telegram.org/bot{self.token}/getUpdates",
                                          params=params, timeout=40)
                if r.status_code == 409:
                    log.error("Telegram 409: another program is reading this bot's updates "
                              "(use a separate bot token for odds-anomaly-bot)")
                    await asyncio.sleep(60)
                    continue
                for upd in r.json().get("result", []):
                    offset = upd["update_id"] + 1
                    cq = upd.get("callback_query")
                    if cq:
                        cq_chat = str(((cq.get("message") or {}).get("chat") or {}).get("id"))
                        if cq_chat == str(self.chat_id) and on_button:
                            answer, buttons = await on_button(cq.get("data") or "")
                            await self.answer_callback(cq["id"], answer)
                            if buttons is not None:
                                await self.edit_buttons(cq["message"]["message_id"], buttons)
                        continue
                    msg = upd.get("message") or {}
                    if str((msg.get("chat") or {}).get("id")) != str(self.chat_id):
                        continue          # ignore anyone who is not you
                    text = (msg.get("text") or "").strip()
                    if text.startswith("/"):
                        for reply in await handler(text):
                            await self.send(reply)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("Telegram polling error: %r", e)
                await asyncio.sleep(5)
