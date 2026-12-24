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


def test_promoted_team_starts_its_streak_again():
    from types import SimpleNamespace
    from oddsbot.streaks import StreakSettings, player_values, team_values
    # newest first: 4 Premier matches this season, then 16 Championship matches last season
    matches = {i: {"league": "eng.1" if i < 4 else "eng.2"} for i in range(20)}
    rows = [{"event_id": i, "ts": 1000 - i, "shots_on_target": 2 if i < 4 else 7} for i in range(20)]
    prow = [dict(r, minutes=90) for r in rows]
    snap = SimpleNamespace(team_series={9: rows}, matches=matches, player_rows={5: prow})
    st = StreakSettings()
    assert len(team_values(snap, 9, "shots_on_target", st)) == 20          # everything
    assert team_values(snap, 9, "shots_on_target", st, league="eng.1") == [2, 2, 2, 2]
    assert player_values(snap, 5, "shots_on_target", st, league="eng.1") == [2, 2, 2, 2]


def test_promoted_team_has_no_pick_until_it_has_ten_matches_in_its_league():
    import dataclasses
    from .synth import build
    from .test_app import NOW, ladder, quote
    from oddsbot.streaks import compute, StreakSettings
    snap, _ = build()
    hot, _ = ladder(snap, 2)
    qs = [quote("codere", TEAM, "away", SHOTS, hot, 4.0), quote("bwin", TEAM, "away", SHOTS, hot, 3.5)]
    assert compute(qs, snap, StreakSettings(), NOW)                       # all its matches in this league
    # the same team, but only its newest 6 matches were in this league (promoted this season)
    away_rows = snap.team_series[2]
    matches = dict(snap.matches)
    for r in away_rows[6:]:
        matches[r["event_id"]] = dict(matches[r["event_id"]], league="eng.2")
    series = dict(snap.team_series)
    series[2] = [dict(r, league="eng.2") if i >= 6 else dict(r, league=None) for i, r in enumerate(away_rows)]
    promoted = dataclasses.replace(snap, matches=matches, team_series=series)
    assert compute(qs, promoted, StreakSettings(), NOW) == []


def test_kambi_bookmakers_are_one_feed():
    from oddsbot.models import book_group
    from oddsbot.streaks import independent_others
    assert book_group("paf") == book_group("leovegas") == book_group("yosports") == book_group("monopoly")
    # best price at Paf: LeoVegas copying it is not "another bookmaker" confirming anything
    assert independent_others({"paf": 2.18, "leovegas": 2.18, "bwin": 2.0, "dazn": 1.9}, "paf") == \
        {"bwin": 2.0, "dazn": 1.9}
