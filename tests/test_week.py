"""A week of matches: far matches read less often, /rachas grouped by day."""
import asyncio
from datetime import date, datetime, timedelta, timezone

from oddsbot import runner
from oddsbot.models import OVER, SHOTS, TEAM, Event, Quote
from oddsbot.notify import MADRID, day_label, format_pick_list

from .test_app import _pick


def test_day_labels():
    today = date(2026, 12, 24)
    assert day_label(today, today) == "Hoy · jueves 24/12"
    assert day_label(date(2026, 12, 25), today) == "Mañana · viernes 25/12"
    assert day_label(date(2026, 12, 26), today) == "Sábado 26/12"


def test_list_has_a_header_per_day_in_order():
    now = datetime.now(MADRID).replace(hour=12, minute=0, second=0, microsecond=0)
    picks = [_pick(now + timedelta(days=3), best=2.10, sid=1), _pick(now + timedelta(hours=8), best=2.40, sid=2),
             _pick(now + timedelta(days=3), best=2.20, sid=3)]
    text = format_pick_list(picks, "Picks")[0]
    third = (now + timedelta(days=3)).date()
    assert text.count("📅") == 2                          # two days, two headers
    assert text.index("HOY") < text.index("Codere 2,40") < text.index(day_label(third).upper()) \
        < text.index("Codere 2,10")
    assert text.count("Athletic Club - Real Betis") == 2  # one match today, another in three days


class _Src:
    name, group = "codere", "codere"

    def __init__(self):
        self.calls = 0

    async def event_quotes(self, ev):
        self.calls += 1
        return [Quote(source="codere", group="codere", event=ev, stat=SHOTS, scope=TEAM, subject="home",
                      line=9.5, side=OVER, odds=1.9 + self.calls / 100)]


def _event(hours, key):
    return Event("codere", key, "Athletic Club", "Real Betis",
                 datetime.now(timezone.utc) + timedelta(hours=hours), key=key)


def test_far_matches_are_read_every_30_minutes_near_ones_every_cycle():
    runner._far_cache.clear()
    src, cfg = _Src(), {"far": {"hours": 48, "refresh_minutes": 30}}
    far1, far2 = _event(120, "f"), _event(120, "f")      # the same match, events of two cycles
    a = asyncio.run(runner._quotes_for(src, far1, cfg))
    b = asyncio.run(runner._quotes_for(src, far2, cfg))
    assert src.calls == 1 and a[0].odds == b[0].odds
    assert b[0].event is far2                             # tied to this cycle's event
    near = _event(5, "n")
    asyncio.run(runner._quotes_for(src, near, cfg))
    asyncio.run(runner._quotes_for(src, near, cfg))
    assert src.calls == 3                                 # near: every time
    runner._far_cache[("codere", "f")] = (runner._far_cache[("codere", "f")][0] - 31 * 60,
                                          runner._far_cache[("codere", "f")][1])
    asyncio.run(runner._quotes_for(src, far1, cfg))
    assert src.calls == 4                                 # 30 minutes later: read again


def test_default_looks_a_week_ahead():
    from oddsbot.config import load_config
    assert load_config()["lookahead_hours"] == 168
