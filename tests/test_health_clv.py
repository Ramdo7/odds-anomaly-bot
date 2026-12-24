"""Closing line value in /balance, and the warning when a bookmaker stops giving prices."""
import asyncio
import re
import time
from datetime import datetime, timedelta, timezone

from oddsbot.runner import QuoteList, check_sources, collect
from oddsbot.storage import Store
from oddsbot.streaks import OUTLIER
from oddsbot.tracking import clv_lines, format_balance

from .test_app import FakeTelegram, _pick


def plain(t):
    return re.sub(r"</?\w+>", "", t)


def _played(store, pk, close, close_h_before=0.5, kind="list"):
    """Record a pick whose match started an hour ago, with its last price before kick-off."""
    store.track_picks([pk], kind)
    ko = int(pk.start.timestamp())
    store.db.execute("UPDATE picks SET close_odds=?, close_seen=? WHERE key=?",
                     (close, ko - int(close_h_before * 3600), f"{kind}|{pk.market_key()}"))
    store.db.commit()


def test_clv_counts_picks_that_closed_lower(tmp_path):
    store = Store(str(tmp_path / "p.sqlite"))
    started = datetime.now(timezone.utc) - timedelta(hours=1)
    _played(store, _pick(started, best=2.40, sid=1), close=2.10)      # closed lower: you beat it
    _played(store, _pick(started, best=2.00, sid=2), close=2.00)      # same
    _played(store, _pick(started, best=1.80, sid=3), close=1.90)      # closed higher
    _played(store, _pick(started, best=2.00, sid=4), close=1.50, close_h_before=10)   # line gone long before
    future = datetime.now(timezone.utc) + timedelta(hours=3)
    _played(store, _pick(future, best=2.00, sid=5), close=1.50)       # not played yet
    c = store.clv(mine=False)
    assert (c["n"], c["beat"], c["same"], c["worse"]) == (3, 1, 1, 1)
    assert abs(c["avg"] - ((2.40 / 2.10 - 1) + 0 + (1.80 / 1.90 - 1)) / 3) < 1e-9
    lines = clv_lines(c)
    assert lines[0].startswith("📉 Cuota de cierre (3 picks): el 33 % cerró más baja")
    assert "(aún pocos)" in lines[0] and "+3,0 % sobre el cierre" in lines[0]
    assert store.clv(mine=True)["n"] == 0 and clv_lines(store.clv(mine=True)) == []
    text = plain(format_balance(store))
    assert "📉 Cuota de cierre (3 picks)" in text and "primera señal" in text


def test_clv_split_by_kind_of_pick(tmp_path):
    store = Store(str(tmp_path / "p.sqlite"))
    started = datetime.now(timezone.utc) - timedelta(hours=1)
    for i in range(5):
        _played(store, _pick(started, best=2.20, sid=i), close=2.00)
        _played(store, _pick(started, best=2.00, sid=100 + i, method=OUTLIER), close=2.20)
    lines = clv_lines(store.clv(mine=False))
    assert len(lines) == 2 and "🎯 100 % más baja, +10,0 % (5)" in lines[1] and "⚠️ 0 % más baja" in lines[1]


def _stats(**quotes):
    return {k: {"events": 5 if v >= 0 else 0, "errors": 2 if v == -1 else 0, "quotes": max(v, 0)}
            for k, v in quotes.items()}


def test_warns_when_a_bookmaker_goes_quiet_and_when_it_comes_back(tmp_path):
    store, tg = Store(str(tmp_path / "p.sqlite")), FakeTelegram()
    cfg = {"health": {"hours": 3}}
    t0 = time.time()
    run = lambda stats, h: asyncio.run(check_sources(cfg, store, tg, stats, now=t0 + h * 3600))
    assert run(_stats(codere=500, paf=80, oddschecker=3000), 0) == []
    assert run(_stats(codere=0, paf=80, oddschecker=3000), 1) == []          # 1 h: still patient
    assert tg.sent == []
    assert run(_stats(codere=0, paf=80, oddschecker=3000), 3.5) == ["codere"]
    assert len(tg.sent) == 1 and "Codere" in tg.sent[0] and "3 h sin dar cuotas" in tg.sent[0]
    assert "encuentra 5 partidos" in tg.sent[0]
    assert run(_stats(codere=0, paf=80, oddschecker=3000), 4) == ["codere"]
    assert len(tg.sent) == 1                                                   # warned once
    assert run(_stats(codere=300, paf=80, oddschecker=3000), 5) == []
    assert len(tg.sent) == 2 and "vuelve a dar cuotas" in tg.sent[1]


def test_no_warning_when_nobody_has_prices(tmp_path):
    store, tg = Store(str(tmp_path / "p.sqlite")), FakeTelegram()
    t0 = time.time()
    for h in (0, 5, 10):          # Christmas break: no matches within 48 h, nobody has prices
        asyncio.run(check_sources({}, store, tg, _stats(codere=0, paf=0, oddschecker=20), now=t0 + h * 3600))
    assert tg.sent == []
    # the first match day after the break: the clock starts now, not 10 hours ago
    asyncio.run(check_sources({}, store, tg, _stats(codere=0, paf=0, oddschecker=900), now=t0 + 11 * 3600))
    assert tg.sent == []


def test_blocked_source_says_why(tmp_path):
    store, tg = Store(str(tmp_path / "p.sqlite")), FakeTelegram()
    t0 = time.time()
    asyncio.run(check_sources({}, store, tg, _stats(oddschecker=900, codere=500), now=t0))
    asyncio.run(check_sources({}, store, tg, _stats(oddschecker=-1, codere=500), now=t0 + 4 * 3600))
    assert "Oddschecker" in tg.sent[0] and "da error" in tg.sent[0]
    assert asyncio.run(check_sources({"health": {"enabled": False}}, store, tg, _stats(codere=0), now=t0)) == []


def test_collect_counts_prices_per_source():
    from oddsbot.models import OVER, SHOTS, TEAM, Event, Quote

    start = datetime.now(timezone.utc) + timedelta(hours=5)

    class Src:
        def __init__(self, name, n, fail=False):
            self.name, self.group, self.n, self.fail = name, name, n, fail

        async def list_events(self, league):
            if self.fail:
                raise RuntimeError("403")
            return [Event(self.name, "1", "Athletic Club", "Real Betis", start, league=league["name"])]

        async def event_quotes(self, ev):
            return [Quote(source=self.name, group=self.name, event=ev, stat=SHOTS, scope=TEAM, subject="home",
                          line=9.5 + i, side=OVER, odds=1.9) for i in range(self.n)]

    cfg = {"lookahead_hours": 48, "leagues": [{"name": "LaLiga", "espn": "esp.1"}]}
    quotes = asyncio.run(collect([Src("codere", 3), Src("paf", 0), Src("bwin", 0, fail=True)], cfg))
    assert isinstance(quotes, QuoteList) and len(quotes) == 3
    assert quotes.stats == {"codere": {"events": 1, "errors": 0, "quotes": 3},
                            "paf": {"events": 1, "errors": 0, "quotes": 0},
                            "bwin": {"events": 0, "errors": 1, "quotes": 0}}
