"""Telegram messages (Spanish)."""
from __future__ import annotations

import asyncio
import html
import logging
import os
from zoneinfo import ZoneInfo

from curl_cffi.requests import AsyncSession

from .detector import ERROR, Alert
from .models import MATCH, PLAYER, STAT_LABELS_ES, UNDER

log = logging.getLogger(__name__)
MADRID = ZoneInfo("Europe/Madrid")

SOURCE_NAMES = {"codere": "Codere", "paf": "Paf", "winamax": "Winamax", "bwin": "bwin", "888sport": "888sport"}
GROUP_NAMES = {"codere": "Codere/Sportium", "kambi": "Paf", "winamax": "Winamax", "bwin": "bwin",
               "888sport": "888sport"}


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
        f"📐 Cuota justa {a.fair_odds:.2f} ({a.fair_p:.0%}): la más prudente de {len(a.refs)} fuente(s)",
        "📊 " + " · ".join(html.escape(r) for r in refs),
    ]
    if a.level == ERROR:
        lines.append("⚠️ Diferencia muy grande: riesgo de anulación por error palpable.")
    return "\n".join(lines)


def _num(x: float) -> str:
    return f"{x:.2f}".replace(".", ",")


def _streak_cond(pk) -> str:
    stat = STAT_LABELS_ES.get(pk.stat, pk.stat)
    return f"{pk.threshold}+ {stat}" if pk.line % 1 == 0.5 else f"más de {pk.line:g} {stat}"


def _pct(p: float) -> str:
    return f"{p:.0%}".replace("%", " %")


LEAGUE_FLAGS = {"esp.1": "🇪🇸", "eng.1": "🏴", "ita.1": "🇮🇹", "ger.1": "🇩🇪", "fra.1": "🇫🇷"}


def suggested_stake(p: float, odds: float, staking: dict | None) -> tuple[float, float] | None:
    """Fractional Kelly: (amount, fraction of the bankroll), or None if staking is off / no edge."""
    if not staking or not staking.get("bankroll"):
        return None
    edge = p * odds - 1
    if edge <= 0 or odds <= 1:
        return None
    frac = edge / (odds - 1) * staking.get("kelly_fraction", 0.25)
    frac = min(frac, staking.get("max_stake_pct", 0.03))
    return round(staking["bankroll"] * frac, 2), frac


def lineup_text(pk) -> str:
    if getattr(pk, "lineup", None) is True:
        return "✅ Titular"
    if getattr(pk, "lineup", None) is False:
        return "🪑 NO es titular (si no juega, la apuesta se anula)"
    return ""


def format_streak_alert(pk, staking: dict | None = None) -> str:
    kickoff = pk.start.astimezone(MADRID).strftime("%d/%m %H:%M")
    src = SOURCE_NAMES.get(pk.best_source, pk.best_source)
    others = " · ".join(f"{SOURCE_NAMES.get(s, s)} {_num(o)}" for s, o in
                        sorted(pk.other_odds.items(), key=lambda kv: -kv[1]))
    head = "🔥 <b>RACHA</b>" if pk.method == "streak" else "📌 <b>PICK</b>"
    flag = LEAGUE_FLAGS.get(getattr(pk, "league", None) or "", "⚽")
    lines = [
        f"{head} · EV {pk.ev:+.0%}",
        f"{flag} {html.escape(pk.home)} - {html.escape(pk.away)} · {kickoff}",
        f"🎯 <b>{html.escape(pk.subject)}</b> — {html.escape(_streak_cond(pk))}",
    ]
    if lineup_text(pk):
        lines.append(lineup_text(pk))
    lines.append(f"📈 Racha: {pk.hits}/{pk.n} últimos partidos · {pk.run} seguidos")
    if pk.method == "model":
        exp = f" (media esperada {pk.expected:.1f})".replace(".", ",") if pk.expected else ""
        p_model = pk.p_model if pk.p_model is not None else pk.p
        lines.append(f"🧮 Modelo{exp}: {_pct(p_model)}")
        if pk.p_market is not None and abs(pk.p - p_model) > 1e-9:
            lines.append(f"🏦 Otras casas: {_pct(pk.p_market)} → mezcla {_pct(pk.p)}")
        streak = f" (racha pura diría {_num(1 / pk.p_streak)})" if pk.p_streak else ""
        lines.append(f"📐 Cuota estimada {_num(pk.est_odds)}{streak}")
    else:
        lines.append(f"📐 Cuota estimada {_num(pk.est_odds)} ({pk.p:.0%})")
    lines.append(f"💰 Mejor cuota <b>{_num(pk.best_odds)}</b> en {html.escape(src)}")
    if others:
        lines.append(f"📊 Resto: {html.escape(others)}")
    stake = suggested_stake(pk.p, pk.best_odds, staking)
    if stake:
        pct = f"{stake[1]:.1%}".replace(".", ",")
        lines.append(f"💶 Importe sugerido: <b>{_num(stake[0])} €</b> ({pct} de tu banca)")
    if pk.method == "streak":
        lines.append("ℹ️ Estimación por racha: no tiene en cuenta rival ni campo.")
    return "\n".join(lines)


def format_streak_list(picks, title: str, max_len: int = 3800) -> list[str]:
    """One or more messages (Telegram limit is 4096 characters), grouped by match."""
    if not picks:
        return [f"{title}\nNo hay sucesos que cumplan el filtro."]
    by_match: dict = {}
    for pk in sorted(picks, key=lambda x: (x.start, x.match_id, -x.ev)):
        by_match.setdefault(pk.match_id, []).append(pk)
    blocks = []
    for items in by_match.values():
        first = items[0]
        flag = LEAGUE_FLAGS.get(getattr(first, "league", None) or "", "⚽")
        head = (f"{flag} <b>{html.escape(first.home)} - {html.escape(first.away)}</b> · "
                f"{first.start.astimezone(MADRID):%H:%M}")
        rows = []
        for pk in items:
            model = f" · mod {pk.p:.0%}" if pk.method == "model" else ""
            mark = {True: " ✅", False: " 🪑"}.get(getattr(pk, "lineup", None), "")
            rows.append(f"• {html.escape(pk.subject)}{mark} {html.escape(_streak_cond(pk))} — {pk.hits}/{pk.n}{model}"
                        f" · est {_num(pk.est_odds)} · {html.escape(SOURCE_NAMES.get(pk.best_source, pk.best_source))}"
                        f" {_num(pk.best_odds)} · <b>EV {pk.ev:+.0%}</b>")
        blocks.append("\n".join([head, *rows]))
    messages, current = [], f"{title} — {len(picks)} sucesos"

    def add(piece: str, sep: str) -> None:
        nonlocal current
        if len(current) + len(sep) + len(piece) > max_len:
            messages.append(current)
            current = piece
        else:
            current += sep + piece

    for b in blocks:
        head, *rows = b.split("\n")
        add(head, "\n\n")
        for row in rows:          # a single match can have more rows than fit in one message
            add(row, "\n")
    messages.append(current)
    return messages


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
                {"command": "rachas", "description": "Sucesos de hoy con EV >= +10 %"},
                {"command": "manana", "description": "Sucesos de mañana con EV >= +10 %"},
                {"command": "balance", "description": "Aciertos, beneficio y CLV de los picks ya jugados"},
                {"command": "resumen", "description": "Resumen de ayer y picks de hoy"},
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
