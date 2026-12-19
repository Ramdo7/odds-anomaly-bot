import asyncio
import json
from datetime import datetime, timedelta, timezone

from oddsbot.__main__ import command_handler
from oddsbot.notify import MADRID, Telegram
from oddsbot.runner import BotState
from oddsbot.streaks import StreakPick


def pick(days_ahead: int, ev_odds: float) -> StreakPick:
    start = datetime.now(MADRID).replace(hour=21, minute=0, second=0, microsecond=0) + timedelta(days=days_ahead)
    return StreakPick("sr:1", "FC Barcelona", "Real Sociedad", start.astimezone(timezone.utc), "team",
                      "Real Sociedad", "shots", 9.5, 17, 20, 4, 19 / 24, ev_odds, "codere")


def test_commands():
    state = BotState()
    handle = command_handler({"streaks": {}}, state)
    assert "primer ciclo" in asyncio.run(handle("/rachas"))[0]
    state.picks = [pick(0, 2.40), pick(0, 1.20), pick(1, 2.00)]   # 1.20 -> EV -5 %: hidden
    state.last_cycle = datetime.now(timezone.utc)
    state.quotes_by_source = {"codere": 600}
    today = asyncio.run(handle("/rachas"))
    assert len(today) == 1 and "1 sucesos" in today[0] and "EV +90%" in today[0]
    tomorrow = asyncio.run(handle("/manana@MiBot"))
    assert "EV +58%" in tomorrow[0]
    assert "codere 600" in asyncio.run(handle("/estado"))[0]
    assert "/rachas" in asyncio.run(handle("/start"))[0]


class FakeTelegramAPI:
    def __init__(self, updates):
        self.updates, self.sent = updates, []

    async def get(self, url, params=None, **kw):
        if self.updates:
            batch, self.updates = self.updates, []
            return type("R", (), {"status_code": 200, "json": lambda s: {"result": batch}})()
        raise asyncio.CancelledError()        # stop the endless loop after one batch

    async def post(self, url, json=None, **kw):
        self.sent.append(json)
        return type("R", (), {"status_code": 200, "text": "ok"})()


def test_only_our_chat_can_use_commands(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    api = FakeTelegramAPI([
        {"update_id": 1, "message": {"chat": {"id": 999}, "text": "/rachas"}},     # stranger
        {"update_id": 2, "message": {"chat": {"id": 42}, "text": "/estado"}},      # you
        {"update_id": 3, "message": {"chat": {"id": 42}, "text": "hola"}}])        # not a command
    tg = Telegram(api)
    seen = []

    async def handler(text):
        seen.append(text)
        return [f"respuesta a {text}"]

    try:
        asyncio.run(tg.poll_commands(handler))
    except asyncio.CancelledError:
        pass
    assert seen == ["/estado"]
    assert [m["text"] for m in api.sent] == ["respuesta a /estado"]
    assert json.dumps(api.sent[0]["chat_id"]) == '"42"'
