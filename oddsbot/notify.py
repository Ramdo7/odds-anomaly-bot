"""Telegram messages (Spanish)."""
from __future__ import annotations

import asyncio
import html
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from curl_cffi.requests import AsyncSession

from .models import PLAYER, STAT_LABELS_ES, book_name

log = logging.getLogger(__name__)
MADRID = ZoneInfo("Europe/Madrid")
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
    return book_name(source)


def others_text(pk, top: int = 4) -> str:
    """The other bookmakers, best price first; with many of them only the best `top`."""
    items = sorted(pk.other_odds.items(), key=lambda kv: -kv[1])
    text = " · ".join(f"{book(s)} {odds(o)}" for s, o in items[:top])
    return text + (f" · y {len(items) - top} más" if len(items) > top else "")


def lineup_text(pk) -> str:
    if pk.scope != PLAYER:
        return ""
    if pk.lineup is True:
        return "✅ Titular"
    if pk.lineup is False:
        return "🪑 NO es titular (si no juega, la apuesta se anula)"
    return ""


LEAGUE_TAGS = {"esp.1": "🇪🇸 LaLiga", "eng.1": "🏴 Premier", "ita.1": "🇮🇹 Serie A",
               "ger.1": "🇩🇪 Bundesliga", "fra.1": "🇫🇷 Ligue 1", "eng.2": "🏴 Championship"}


def league_tag(pk) -> str:
    return LEAGUE_TAGS.get(getattr(pk, "league", None) or "", "⚽")


def format_pick_alert(pk) -> str:
    """Automatic Telegram alert for one pick."""
    outlier = pk.method == "outlier"
    head = "⚠️ <b>CUOTA FUERA DE MERCADO</b>" if outlier else "🎯 <b>PICK</b>"
    lines = [
        f"{head} · EV {pct(pk.ev)}",
        f"<b>{html.escape(bet_text(pk))}</b>",
        f"{league_tag(pk)} · {html.escape(pk.home)} - {html.escape(pk.away)} · {kickoff(pk.start)}",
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


def _split(blocks: list, header: str, limit: int = 3600) -> list[tuple[str, list]]:
    """blocks: [(match title, [(pick, text), ...])]; long lists go into several messages
    (Telegram: 4096 characters). Returns [(text, [picks in that message])]."""
    msgs, cur, cur_picks = [], header, []
    for title, rows in blocks:
        part, part_picks = "\n\n" + title, []
        for pk, row in rows:
            if len(cur) + len(part) + len(row) + 1 > limit:
                if part_picks:
                    cur, cur_picks = cur + part, cur_picks + part_picks
                msgs.append((cur, cur_picks))
                cur, cur_picks = header + " (sigue)", []
                part, part_picks = "\n\n" + title + " (sigue)", []
            part += "\n" + row
            part_picks.append(pk)
        cur, cur_picks = cur + part, cur_picks + part_picks
    msgs.append((cur, cur_picks))
    return msgs


WEEKDAYS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def day_label(day, today=None) -> str:
    """"Hoy · jueves 24/12", "Mañana · viernes 25/12", "Sábado 26/12"."""
    today = today or datetime.now(MADRID).date()
    name = f"{WEEKDAYS[day.weekday()]} {day:%d/%m}"
    if day == today:
        return f"Hoy · {name}"
    if (day - today).days == 1:
        return f"Mañana · {name}"
    return name[0].upper() + name[1:]


def format_pick_list(picks: list, title: str) -> list[str]:
    """/rachas: grouped by match; every pick shows fair odds vs each bookmaker and the stake."""
    return [text for text, _ in format_pick_list_parts(picks, title)]


def format_pick_list_parts(picks: list, title: str) -> list[tuple[str, list]]:
    """Like format_pick_list, plus the picks of each message (for its "Apostado" buttons).
    Picks are numbered 1, 2, 3... so that each button says which one it is."""
    if not picks:
        return [(f"{title}\nNo hay picks que cumplan los filtros.", [])]
    by_match: dict = {}
    for pk in sorted(picks, key=lambda x: (x.start, x.match_id, -x.ev)):
        by_match.setdefault(pk.match_id, []).append(pk)
    blocks = []
    number = 0
    last_day = None
    for items in by_match.values():
        first = items[0]
        title_row = (f"{league_tag(first)} · <b>{html.escape(first.home)} - {html.escape(first.away)}</b> · "
                     f"{first.start.astimezone(MADRID):%H:%M}")
        day = first.start.astimezone(MADRID).date()
        if day != last_day:                  # a header for every day
            title_row = f"📅 <b>{day_label(day).upper()}</b>\n\n" + title_row
            last_day = day
        rows = []
        for pk in items:
            number += 1
            pk.number = number
            icon = "⚠️" if pk.method == "outlier" else "🎯"
            mark = {True: " ✅", False: " 🪑"}.get(pk.lineup, "") if pk.scope == PLAYER else ""
            who = "otras casas" if pk.method == "outlier" else "modelo"
            rest = f" (resto: {others_text(pk)})" if pk.other_odds else " (solo esta casa)"
            streak = f" · racha {pk.hits}/{pk.n}" if pk.n else ""
            rows.append((pk, f"{number}. {icon} <b>{html.escape(bet_text(pk))}</b>{mark}\n"
                        f"    Justa {odds(pk.est_odds)} ({who}) → <b>{book(pk.best_source)} {odds(pk.best_odds)}</b>"
                        f"{html.escape(rest)}\n"
                        f"    EV {pct(pk.ev)} · apuesta <b>{eur(pk.stake)}</b>{streak}"))
        blocks.append((title_row, rows))
    n_out = sum(p.method == "outlier" for p in picks)
    header = (f"{title} — {len(picks) - n_out} picks del modelo"
              + (f" y {n_out} cuotas fuera de mercado" if n_out else "")
              + "\n🎯 pick del modelo · ⚠️ cuota fuera de mercado · 💸 pulsa el botón del que apuestes")
    return _split(blocks, header)


def keyboard(buttons: list) -> dict:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}


def bet_buttons(pick_id: int, bet: bool) -> list:
    """Button of an automatic alert."""
    if bet:
        return [[("✅ Apostado (toca para deshacer)", f"unbet:{pick_id}")]]
    return [[("💸 Lo he apostado", f"bet:{pick_id}")]]


def list_buttons(items: list) -> list:
    """/rachas: one button per pick. items: [(number, short text, pick id, already bet?)]"""
    out = []
    for number, short, pid, bet in items:
        if pid is None:
            continue
        label = f"{number}. {short}"[:40]
        out.append([(f"✅ {label}", f"unbet:{pid}") if bet else (f"💸 {label}", f"bet:{pid}")])
    return out


def balance_buttons() -> list:
    return [[("📋 Detalle de lo recomendado", "detail:all")], [("📋 Detalle de tus apuestas", "detail:mine")]]


def toggle_button(keyboard: list, data: str) -> list:
    """Flip the pressed button (💸 bet <-> ✅ unbet) and keep the rest of the keyboard as it was."""
    action, _, pid = data.partition(":")
    out = []
    for row in keyboard or []:
        new_row = []
        for b in row:
            text, cb = b.get("text", ""), b.get("callback_data", "")
            if cb == data:
                rest = text.split(" ", 1)[1] if " " in text else text
                if rest.startswith("Lo he apostado") or rest.startswith("Apostado"):
                    text, cb = ("✅ Apostado (toca para deshacer)", f"unbet:{pid}") if action == "bet" \
                        else ("💸 Lo he apostado", f"bet:{pid}")
                else:
                    text, cb = (f"✅ {rest}", f"unbet:{pid}") if action == "bet" else (f"💸 {rest}", f"bet:{pid}")
            new_row.append((text, cb))
        out.append(new_row)
    return out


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
                {"command": "rachas", "description": "Todos los picks de los próximos 7 días, por día y partido"},
                {"command": "balance", "description": "Ganancias y pérdidas de cada día en euros"},
                {"command": "resumen", "description": "Resultados de ayer y picks de hoy"},
                {"command": "simular", "description": "Qué habría pasado en los partidos ya jugados"},
                {"command": "estado", "description": "Estado del bot"},
            ]})

    async def poll_commands(self, handler, on_button=None) -> None:
        """Long-poll getUpdates forever: commands from our own chat go to handler(text),
        button presses to on_button(data, keyboard) -> (short answer, new buttons or None).
        handler may return plain texts or (text, buttons) pairs."""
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
                            keyboard = ((cq.get("message") or {}).get("reply_markup") or {}).get("inline_keyboard")
                            result = await on_button(cq.get("data") or "", keyboard)
                            answer, buttons = result[0], result[1]
                            await self.answer_callback(cq["id"], answer)
                            if buttons is not None:
                                await self.edit_buttons(cq["message"]["message_id"], buttons)
                            for extra in (result[2] if len(result) > 2 else []):     # e.g. /balance details
                                await self.send(extra)
                        continue
                    msg = upd.get("message") or {}
                    if str((msg.get("chat") or {}).get("id")) != str(self.chat_id):
                        continue          # ignore anyone who is not you
                    text = (msg.get("text") or "").strip()
                    if text.startswith("/"):
                        for reply in await handler(text):
                            if isinstance(reply, tuple):
                                await self.send(reply[0], reply[1] or None)
                            else:
                                await self.send(reply)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("Telegram polling error: %r", e)
                await asyncio.sleep(5)
