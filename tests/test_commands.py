import asyncio
import json
import re
from datetime import datetime, timedelta, timezone

from oddsbot.__main__ import command_handler
from oddsbot.notify import MADRID, Telegram
from oddsbot.runner import BotState
from oddsbot.storage import Store
from oddsbot.streaks import StreakPick


def pick(days_ahead: int, best: float) -> StreakPick:
    start = datetime.now(MADRID).replace(hour=21, minute=0, second=0, microsecond=0) + timedelta(days=days_ahead)
    return StreakPick("sr:1", "FC Barcelona", "Real Sociedad", start.astimezone(timezone.utc), "team",
                      "Real Sociedad", "shots", 9.5, 17, 20, 4, 0.625, best, "codere",
                      other_odds={"bwin": 1.70, "paf": 1.65}, home_id=1, away_id=2, subject_id=2, stake=15)


def test_commands(tmp_path):
    state = BotState()
    handle = command_handler({"picks": {}, "calibration_path": str(tmp_path / "c.json")}, state,
                             Store(str(tmp_path / "p.sqlite")))
    assert "primer ciclo" in asyncio.run(handle("/rachas"))[0]
    state.picks = [pick(0, 2.40), pick(1, 2.00)]
    state.last_cycle = datetime.now(timezone.utc)
    state.quotes_by_source = {"codere": 600}
    store = Store(str(tmp_path / "p.sqlite"))
    store.track_picks(state.picks, "list")                 # the bot records every pick each cycle
    handle = command_handler({"picks": {}, "calibration_path": str(tmp_path / "c.json")}, state, store)
    replies = asyncio.run(handle("/rachas"))
    today = [re.sub(r"</?b>", "", text) for text, _ in replies]
    buttons = replies[0][1]
    pid = store.pick_id("list", state.picks[0])
    assert buttons[0] == [("💸 1. Real Sociedad 10+ remates", f"bet:{pid}")] and len(buttons) == 2
    assert "1. 🎯 Real Sociedad 10+ remates" in today[0]
    assert len(today) == 1 and "2 picks del modelo" in today[0] and "próximos 7 días" in today[0]
    assert "Justa 1,60 (modelo) → Codere 2,40" in today[0] and "bwin 1,70" in today[0]
    assert "apuesta 15 €" in today[0] and "racha 17/20" in today[0]
    # today's and tomorrow's picks together, each day with its header, today first
    assert "📅 HOY · " in today[0] and "📅 MAÑANA · " in today[0]
    assert today[0].index("HOY") < today[0].index("Codere 2,40") < today[0].index("MAÑANA") \
        < today[0].index("Codere 2,00")
    assert asyncio.run(handle("/manana@MiBot"))[0][0] == replies[0][0]     # old command: same list
    assert "Codere 600" in asyncio.run(handle("/estado"))[0]
    text, buttons = asyncio.run(handle("/balance"))[0]
    assert "Balance" in text and buttons[0][0][1] == "detail:all" and buttons[1][0][1] == "detail:mine"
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
