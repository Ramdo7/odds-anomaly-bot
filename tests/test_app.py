"""The LaLiga app: model picks with streak, out-of-market prices, stakes, euros per day, Telegram."""
import asyncio
import math
import random
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from oddsbot.calibration import Calibration, fit_platt, log_loss
from oddsbot.history import History, parse_lineup
from oddsbot.models import FOULS_COMMITTED, OVER, PLAYER, SHOTS, TEAM, UNDER, Event, Quote
from oddsbot.notify import bet_buttons, format_pick_alert, format_pick_list
from oddsbot.runner import BotState, add_lineups, check_pushed_lineups, get_models, maybe_daily_summary
from oddsbot.storage import Store
from oddsbot.streaks import (MODEL, OUTLIER, StreakPick, StreakSettings, compute, is_alert, stake_for,
                             team_values)
from oddsbot.tracking import format_balance, format_daily, settle_picks

from .synth import START_TS, build
from oddsbot.notify import MADRID as MADRID_TZ

NOW = datetime.fromtimestamp(START_TS, timezone.utc) + timedelta(days=800)
KICKOFF = NOW + timedelta(hours=8)


@pytest.fixture(scope="module")
def league():
    return build()


def plain(text: str) -> str:
    return re.sub(r"</?b>", "", text)


def quote(source, scope, subject, stat, line, odds, side=OVER, home="Athletic Club", away="Real Betis"):
    ev = Event(source, "1", home, away, KICKOFF, key=f"{source}:1")
    return Quote(source=source, group=source, event=ev, stat=stat, scope=scope, subject=subject,
                 subject_key=subject.lower(), line=line, side=side, odds=odds)


def ladder(snap, team_id, stat=SHOTS):
    """Lines where the team's streak is >= 60 % / < 60 % (newest 20 matches before NOW)."""
    values = team_values(snap, team_id, stat, StreakSettings())
    hot = max(k for k in range(1, 40) if sum(v >= k for v in values) / len(values) >= 0.6)
    cold = min(k for k in range(1, 40) if sum(v >= k for v in values) / len(values) < 0.3)
    return hot - 0.5, cold - 0.5


# ---------------------------------------------------------------- stakes
def test_stake_levels():
    st = StreakSettings()
    assert [stake_for(ev, st) for ev in (0.10, 0.20, 0.21, 0.35, 0.36, 1.5)] == [10, 10, 15, 15, 20, 20]
    cfg = {"stakes": [{"up_to_ev": 0.2, "eur": 10}, {"up_to_ev": 0.35, "eur": 15}, {"eur": 20}],
           "picks": {"min_hit_rate": 0.6}, "out_of_market": {"enabled": False, "min_ev": 0.2}}
    st = StreakSettings.from_cfg(cfg)
    assert st.stake_levels == [[0.2, 10], [0.35, 15], [None, 20]] and not st.outliers and st.outlier_min_ev == 0.2


# ---------------------------------------------------------------- model picks
def test_model_picks_need_streak_fair_odds_and_ev(league):
    snap, _ = league
    hot, cold = ladder(snap, 2)
    qs = [quote("codere", TEAM, "away", SHOTS, hot, 4.0), quote("bwin", TEAM, "away", SHOTS, hot, 3.5),
          quote("codere", TEAM, "away", SHOTS, cold, 5.5), quote("bwin", TEAM, "away", SHOTS, cold, 5.0)]
    picks = compute(qs, snap, StreakSettings(), NOW)
    model = [p for p in picks if p.method == MODEL]
    assert len(model) == 1
    pk = model[0]
    assert pk.line == hot and pk.hits / pk.n >= 0.6 and pk.est_odds <= 2.0 and pk.ev >= 0.10
    assert pk.best_source == "codere" and pk.other_odds == {"bwin": 3.5}
    assert pk.stake == stake_for(pk.ev, StreakSettings()) and pk.stake in (10, 15, 20)
    assert pk.subject == "Real Betis" and pk.home == "Athletic Club"
    assert picks.prices[pk.key()] == 4.0
    # stricter streak: nothing
    assert [p for p in compute(qs, snap, StreakSettings(min_hit_rate=0.99), NOW) if p.method == MODEL] == []


def test_one_line_per_market(league):
    snap, _ = league
    hot, _ = ladder(snap, 2)
    qs = [quote("codere", TEAM, "away", SHOTS, hot, 4.0), quote("codere", TEAM, "away", SHOTS, hot - 1, 3.0)]
    picks = compute(qs, snap, StreakSettings(), NOW)
    assert len({p.market_key() for p in picks}) == len(picks)


# ---------------------------------------------------------------- out of market
def test_out_of_market_price(league):
    snap, _ = league
    _, cold = ladder(snap, 1)
    values = team_values(snap, 1, SHOTS, StreakSettings())
    # a line Athletic reaches in 40-60 % of its matches; streak rule set at 40 % for this test
    hot = next(k for k in range(30, 0, -1) if 0.4 <= sum(v >= k for v in values) / len(values) < 0.6) - 0.5
    st = StreakSettings(min_hit_rate=0.4)
    p_model = compute([quote("codere", TEAM, "home", SHOTS, hot, 5.0)], snap, st, NOW)[0].p_model
    assert 0.4 < p_model < 0.75
    best = round(1.05 / p_model, 2)                 # model EV about +5 %: not a model pick (needs +10 %)
    other = round(1 / ((1.30 / best) * 1.07), 2)    # the others' fair price: EV about +30 %
    qs = [quote("winamax", TEAM, "home", SHOTS, hot, best),
          quote("codere", TEAM, "home", SHOTS, hot, other), quote("paf", TEAM, "home", SHOTS, hot, other + 0.03)]
    picks = compute(qs, snap, st, NOW)
    assert len(picks) == 1
    pk = picks[0]
    assert pk.method == OUTLIER and pk.best_source == "winamax" and pk.hits / pk.n >= 0.4
    assert pk.p == pytest.approx(statistics_median([(1 / other) / 1.07, (1 / (other + 0.03)) / 1.07]))
    assert pk.ev == pytest.approx(best * pk.p - 1) and pk.ev >= 0.15
    # with an under price the bookmaker's own margin is removed
    qs.append(quote("codere", TEAM, "home", SHOTS, hot, 3.0, side=UNDER))
    pk2 = compute(qs, snap, st, NOW)[0]
    assert pk2.p_market == pytest.approx(statistics_median([(1 / other) / (1 / other + 1 / 3.0),
                                                            (1 / (other + 0.03)) / 1.07]))
    # only one other bookmaker: not enough
    assert compute(qs[:2], snap, st, NOW) == []
    # switched off
    assert compute(qs, snap, StreakSettings(min_hit_rate=0.4, outliers=False), NOW) == []
    # the model disagrees (it would lose money at that price): no pick
    low = round(0.90 / p_model, 2)
    other_low = round(1 / ((1.30 / low) * 1.07), 2)
    disagree = [quote("winamax", TEAM, "home", SHOTS, hot, low), quote("codere", TEAM, "home", SHOTS, hot, other_low),
                quote("paf", TEAM, "home", SHOTS, hot, other_low)]
    assert compute(disagree, snap, st, NOW) == []
    # no streak (Athletic rarely reaches the "cold" line): no pick, however much the others disagree
    cold_qs = [quote("winamax", TEAM, "home", SHOTS, cold, 2.60), quote("codere", TEAM, "home", SHOTS, cold, 1.80),
               quote("paf", TEAM, "home", SHOTS, cold, 1.85)]
    assert compute(cold_qs, snap, StreakSettings(), NOW) == []
    assert compute(cold_qs, snap, StreakSettings(outlier_require_streak=False, outlier_model_min_ev=-1), NOW)


def statistics_median(xs):
    import statistics
    return statistics.median(xs)


def test_alert_rules():
    base = dict(event_key="k", home="A", away="B", start=KICKOFF, scope=TEAM, subject="A", stat=SHOTS,
                line=9.5, hits=14, n=20, run=2, best_source="codere")
    st = StreakSettings()
    single = StreakPick(p=0.6, best_odds=2.2, **base)                      # EV +32 %, only one bookmaker
    assert not is_alert(single, st)
    two = StreakPick(p=0.6, best_odds=2.2, other_odds={"bwin": 1.9}, **base)
    assert is_alert(two, st)
    weak = StreakPick(p=0.6, best_odds=1.9, other_odds={"bwin": 1.8}, **base)   # EV +14 %: list only
    assert not is_alert(weak, st)
    out = StreakPick(p=0.55, best_odds=2.4, other_odds={"bwin": 1.7, "paf": 1.7}, method=OUTLIER, **base)
    assert is_alert(out, st)


# ---------------------------------------------------------------- messages
def _pick(start, best=2.40, p=0.625, method=MODEL, scope=TEAM, sid=7, stake=15, others=None):
    return StreakPick("k", "Athletic Club", "Real Betis", start, scope, "Real Betis" if scope == TEAM else "Iñaki",
                      SHOTS, 9.5, 14, 20, 3, p, best, "codere", other_odds=others or {"bwin": 1.70, "paf": 1.65},
                      home_id=1, away_id=2, subject_id=sid, team_id=2, method=method, stake=stake, expected=10.2)


def test_messages_show_fair_odds_bookmakers_and_stake():
    pk = _pick(KICKOFF)
    alert = plain(format_pick_alert(pk))
    assert "Real Betis 10+ remates" in alert and "Apuesta 15 € en Codere a 2,40" in alert
    assert "Cuota justa según el modelo: 1,60" in alert and "bwin 1,70 · Paf 1,65" in alert
    assert "Racha: 14/20" in alert
    out = plain(format_pick_alert(_pick(KICKOFF, method=OUTLIER)))
    assert "FUERA DE MERCADO" in out and "según las otras casas" in out
    listing = plain(format_pick_list([pk, _pick(KICKOFF, method=OUTLIER, sid=8, scope=PLAYER)], "Picks de hoy")[0])
    assert "1 picks del modelo y 1 cuotas fuera de mercado" in listing
    assert "Justa 1,60 (modelo) → Codere 2,40 (resto: bwin 1,70 · Paf 1,65)" in listing
    assert "Justa 1,60 (otras casas)" in listing and "apuesta 15 €" in listing
    assert "No hay picks" in format_pick_list([], "Picks de hoy")[0]
    many = format_pick_list([_pick(KICKOFF + timedelta(minutes=i), sid=i) for i in range(80)], "Picks")
    assert len(many) > 1 and all(len(m) <= 4000 for m in many)


# ---------------------------------------------------------------- euros
def _settle_all(store, results):
    for key, res in results.items():
        store.settle(key, res, 5)


def test_balance_in_euros_per_day(tmp_path):
    store = Store(str(tmp_path / "p.sqlite"))
    d1 = datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc)
    d2 = d1 + timedelta(days=1)
    a = _pick(d1, best=2.40, stake=15, sid=1)          # won: +21
    b = _pick(d1, best=2.00, stake=10, sid=2)          # lost: -10
    c = _pick(d2, best=1.90, stake=20, sid=3)          # won: +18
    d = _pick(d2, best=3.00, stake=10, sid=4, scope=PLAYER)   # void
    e = _pick(d2 + timedelta(days=5), stake=10, sid=5)        # pending
    store.track_picks([a, b, c, d, e], "list")
    store.track_picks([a, c], "push")
    _settle_all(store, {f"list|{a.market_key()}": 1, f"list|{b.market_key()}": 0, f"list|{c.market_key()}": 1,
                        f"list|{d.market_key()}": -1, f"push|{a.market_key()}": 1, f"push|{c.market_key()}": 1})
    every = store.daily(mine=False)
    days = list(every["days"].values())
    assert [round(x["profit"], 2) for x in days] == [11.0, 18.0]
    assert days[1]["void"] == 1 and every["pending"] == {"n": 1, "staked": 10.0}
    assert store.daily(mine=True)["days"] == {}                # nothing marked as bet yet
    store.mark_bet(store.pick_id("push", a), True)
    mine = store.daily(mine=True)
    assert [round(x["profit"], 2) for x in mine["days"].values()] == [21.0]
    text = plain(format_balance(store))
    assert "Tus apuestas" in text and "19/12  +21 €  (1 apuesta: 1 ✅ 0 ❌)" in text
    assert "20/12  +18 €" in text and "Total: +29 € (apostado 45 €)" in text
    assert "Pendientes: 1 (10 € en juego)" in text and "ROI" not in text


def test_settlement(league, tmp_path):
    snap, _ = league
    store = Store(str(tmp_path / "p.sqlite"))
    eid = max(snap.matches)
    m = snap.matches[eid]
    start = datetime.fromtimestamp(m["ts"], timezone.utc)
    real = snap.team_match[(eid, m["home_id"])][SHOTS]
    won = StreakPick("k", "A", "B", start, TEAM, "A", SHOTS, real - 0.5, 10, 20, 1, 0.6, 2.0, "codere",
                     home_id=m["home_id"], away_id=m["away_id"], subject_id=m["home_id"], team_id=m["home_id"], stake=10)
    prow = snap.event_players[eid][0]
    lost = StreakPick("k", "A", "B", start, PLAYER, "P", FOULS_COMMITTED, prow[FOULS_COMMITTED] + 0.5, 10, 20, 1,
                      0.6, 2.0, "codere", home_id=m["home_id"], away_id=m["away_id"], subject_id=prow["player_id"],
                      team_id=prow["team_id"], stake=20)
    ghost = StreakPick("k", "A", "B", start, PLAYER, "G", SHOTS, 0.5, 10, 20, 1, 0.6, 2.0, "codere",
                       home_id=m["home_id"], away_id=m["away_id"], subject_id=999999, team_id=1, stake=10)
    store.track_picks([won, lost, ghost], "list")
    assert settle_picks(store, snap) == 3
    day = list(store.daily(mine=False)["days"].values())[0]
    assert (day["won"], day["lost"], day["void"], day["profit"]) == (1, 1, 1, pytest.approx(10 - 20))


# ---------------------------------------------------------------- full cycle
class FakeHistory:
    version = 1

    def __init__(self, snap, lineup=None):
        self.snap, self.lineup_data = snap, lineup

    async def sync(self):
        return 0

    def snapshot(self):
        return self.snap

    def counts(self):
        return {"with_stats": len(self.snap.matches), "leagues": {"esp.1": len(self.snap.matches)}}

    async def lineup(self, league, home_id, away_id, kickoff):
        return self.lineup_data


class FakeTelegram:
    enabled = True

    def __init__(self):
        self.sent, self.buttons = [], []

    async def send(self, text, buttons=None):
        self.sent.append(text)
        self.buttons.append(buttons)
        return len(self.sent)


def test_full_cycle(league, tmp_path, monkeypatch):
    from oddsbot import runner
    snap, _ = league
    soon = datetime.now(timezone.utc) + timedelta(hours=5)
    hot, cold = ladder(snap, 2)

    def q(source, line, odds_):
        ev = Event(source, "1", "Athletic Club", "Real Betis", soon, key=f"{source}:1")
        return Quote(source=source, group=source, event=ev, stat=SHOTS, scope=TEAM, subject="away",
                     subject_key="away", line=line, side=OVER, odds=odds_)

    quotes = [q("codere", hot, 4.0), q("bwin", hot, 1.30)]

    async def fake_collect(sources, cfg):
        return quotes

    monkeypatch.setattr(runner, "collect", fake_collect)
    monkeypatch.setattr(runner, "build_sources", lambda client, cfg: [])
    cfg = {"picks": {}, "daily_summary": {"enabled": False}, "calibration_path": str(tmp_path / "c.json")}
    store, tg, state = Store(str(tmp_path / "p.sqlite")), FakeTelegram(), BotState()
    preview = asyncio.run(runner.run_cycle(None, cfg, store, tg, dry_run=True, history=FakeHistory(snap), state=state))
    assert preview and tg.sent == [] and store.daily(mine=False)["pending"]["n"] == 0     # dry run: nothing stored
    sent = asyncio.run(runner.run_cycle(None, cfg, store, tg, history=FakeHistory(snap), state=state))
    assert len(sent) == 1 and "PICK" in tg.sent[0]
    assert tg.buttons[0][0][0][1] == f"bet:{store.pick_id('list', sent[0])}"   # same pick as in /rachas
    assert store.daily(mine=False)["pending"]["n"] == 1
    asyncio.run(runner.run_cycle(None, cfg, store, tg, history=FakeHistory(snap), state=state))
    assert len(tg.sent) == 1                                                   # not sent twice


def test_daily_summary_once(tmp_path):
    store, tg = Store(str(tmp_path / "p.sqlite")), FakeTelegram()
    cfg = {"daily_summary": {"enabled": True, "hour": 0}, "picks": {}}
    today_pick = _pick(datetime.now(timezone.utc) + timedelta(hours=1))
    asyncio.run(maybe_daily_summary(cfg, store, tg, [today_pick]))
    asyncio.run(maybe_daily_summary(cfg, store, tg, [today_pick]))
    assert "Resumen del" in tg.sent[0] and len([m for m in tg.sent if "Resumen del" in m]) == 1


def test_daily_summary_shows_yesterday_in_euros(tmp_path):
    store = Store(str(tmp_path / "p.sqlite"))
    from oddsbot.notify import MADRID
    today = datetime.now(MADRID).date()
    y = datetime(today.year, today.month, today.day, 20, tzinfo=MADRID) - timedelta(days=1)
    pk = _pick(y.astimezone(timezone.utc), best=2.0, stake=20)
    store.track_picks([pk], "list")
    store.settle(f"list|{pk.market_key()}", 1, 12)
    text = plain(format_daily(today, store, [], [])[0])
    assert "Todo lo recomendado ayer: +20 €" in text and "✅ Real Betis 10+ remates (hizo 12) · 20 € a 2,00 → +20 €" in text


def test_button(tmp_path):
    from oddsbot.__main__ import button_handler
    store = Store(str(tmp_path / "p.sqlite"))
    pk = _pick(KICKOFF)
    store.track_picks([pk], "list")
    pid = store.pick_id("list", pk)
    answer, buttons = asyncio.run(button_handler(store)(f"bet:{pid}"))
    assert "Apuntado: 15 € a 2.40" in answer and buttons == bet_buttons(pid, True) and store.is_bet(pid)
    assert asyncio.run(button_handler(store)(f"unbet:{pid}"))[1] == bet_buttons(pid, False)
    assert not store.is_bet(pid)
    assert asyncio.run(button_handler(store)("rubbish"))[1] is None


def test_list_buttons_toggle_only_the_pressed_one(tmp_path):
    from oddsbot.__main__ import button_handler
    from oddsbot.notify import list_buttons
    store = Store(str(tmp_path / "p.sqlite"))
    a, b = _pick(KICKOFF, sid=1), _pick(KICKOFF, sid=2)
    store.track_picks([a, b], "list")
    ia, ib = store.pick_id("list", a), store.pick_id("list", b)
    kb = list_buttons([(1, "Real Betis 10+ remates", ia, False), (2, "Iñaki 1+ remates", ib, False)])
    as_telegram = [[{"text": t, "callback_data": d} for t, d in row] for row in kb]   # what Telegram sends back
    _, new = asyncio.run(button_handler(store)(f"bet:{ib}", as_telegram))
    assert new == [[("💸 1. Real Betis 10+ remates", f"bet:{ia}")], [("✅ 2. Iñaki 1+ remates", f"unbet:{ib}")]]
    assert store.is_bet(ib) and not store.is_bet(ia)
    mine = store.daily(mine=True)
    assert mine["pending"] == {"n": 1, "staked": 15.0}


def test_models_are_cached(league, tmp_path):
    snap, _ = league
    hist, state = SimpleNamespace(version=1), BotState()
    cfg = {"picks": {}, "calibration_path": str(tmp_path / "none.json")}
    m1 = get_models(cfg, snap, hist, state)
    assert get_models(cfg, snap, hist, state) is m1
    hist.version = 2
    assert get_models(cfg, snap, hist, state) is not m1


# ---------------------------------------------------------------- line-ups
def test_lineups(tmp_path):
    rosters = [{"athlete": {"id": str(i)}, "starter": i <= 22} for i in range(1, 30)]
    assert parse_lineup({"rosters": [{"roster": rosters[:15]}, {"roster": rosters[15:]}]})[1] is True
    assert parse_lineup({"rosters": [{}, {}]}) is None
    soon = datetime.now(timezone.utc) + timedelta(minutes=50)
    starter, benched = _pick(soon, scope=PLAYER, sid=7), _pick(soon, scope=PLAYER, sid=8)
    hist = FakeHistory(None, {7: True, 8: False})
    asyncio.run(add_lineups([starter, benched], hist, 90))
    assert (starter.lineup, benched.lineup) == (True, False)
    assert "🪑" in format_pick_list([benched], "t")[0] and "NO es titular" in format_pick_alert(benched)
    store, tg = Store(str(tmp_path / "p.sqlite")), FakeTelegram()
    store.track_picks([starter, benched], "push")
    asyncio.run(check_pushed_lineups(store, hist, tg, 90))
    asyncio.run(check_pushed_lineups(store, hist, tg, 90))
    assert len(tg.sent) == 1 and "NO es titular" in tg.sent[0]


# ---------------------------------------------------------------- history: only LaLiga
def test_history_keeps_only_laliga(tmp_path):
    h = History(None, str(tmp_path / "h.sqlite"), {}, ["esp.1"])
    h.db.execute("INSERT INTO hist_matches VALUES (1, 2026, 100, 10, 'A', 11, 'B', 1, 'esp.1')")
    h.db.execute("INSERT INTO hist_matches VALUES (2, 2026, 100, 20, 'C', 21, 'D', 1, 'eng.1')")
    for eid, t in ((1, 10), (1, 11), (2, 20), (2, 21)):
        h.db.execute("INSERT INTO hist_team VALUES (?,?,100,10,4,5,2,11,3)", (eid, t))
    h.db.commit()
    snap = h.snapshot()
    assert set(snap.matches) == {1} and set(snap.team_names) == {10, 11} and 20 not in snap.team_series


# ---------------------------------------------------------------- recalibration
def _overconfident_bins(seed, n=20000):
    rng = random.Random(seed)
    bins = {}
    for _ in range(n):
        x = rng.uniform(-3, 3)
        y = rng.random() < 1 / (1 + math.exp(-0.7 * x))
        cell = bins.setdefault(round(x * 20) / 20, [0, 0])
        cell[0] += 1
        cell[1] += y
    return bins


def test_recalibration():
    bins = _overconfident_bins(3)
    a, b = fit_platt(bins)
    assert b == pytest.approx(0.7, abs=0.05) and log_loss(bins, a, b) < log_loss(bins)
    rep = SimpleNamespace(bins={(0, "jugadores", SHOTS): _overconfident_bins(1),
                                (1, "jugadores", SHOTS): _overconfident_bins(2)})
    cal = Calibration.fit(rep)
    assert cal.apply("jugadores", SHOTS, 0.85) < 0.82 and cal.apply("equipos", SHOTS, 0.85) == 0.85


# ---------------------------------------------------------------- odds archive and simulation
def _past_match_quotes(snap, eid, line, best, other):
    """Quotes for a match that is already in the history, as they would have been seen before it."""
    m = snap.matches[eid]
    start = datetime.fromtimestamp(m["ts"], timezone.utc)
    names = {1: "Athletic Club", 2: "Real Betis"}
    home, away = snap.team_names[m["home_id"]], snap.team_names[m["away_id"]]
    out = []
    for source, price in (("codere", best), ("bwin", other)):
        ev = Event(source, "1", names.get(m["home_id"], home), names.get(m["away_id"], away), start, key=f"{source}:{eid}")
        out.append(Quote(source=source, group=source, event=ev, stat=SHOTS, scope=TEAM, subject="home",
                         subject_key="home", line=line, side=OVER, odds=price))
    return out, start


def test_archive_keeps_price_changes_and_replays_any_moment(league, tmp_path):
    from oddsbot.archive import Archive
    from oddsbot.streaks import Resolver, gather
    snap, _ = league
    eid = max(snap.matches)
    quotes, start = _past_match_quotes(snap, eid, 10.5, 2.10, 1.90)
    arch = Archive(str(tmp_path / "a.sqlite"))
    seen_at = start - timedelta(hours=6)
    lines = gather(quotes, Resolver(snap, StreakSettings()), seen_at)
    assert arch.record(*lines, now=start.timestamp() - 5 * 3600) == 2
    assert arch.record(*lines, now=start.timestamp() - 4 * 3600) == 0          # unchanged: nothing stored
    quotes[0].odds = 2.40                                                     # Codere moves 1 h before
    assert arch.record(*gather(quotes, Resolver(snap, StreakSettings()), seen_at),
                       now=start.timestamp() - 3600) == 1
    m = snap.matches[eid]
    day = start.astimezone(MADRID_TZ).date()
    assert arch.matches() == [(m["home_id"], m["away_id"], day, int(start.timestamp()))]
    at = lambda moment: next(iter(arch.lines_at(m["home_id"], m["away_id"], day, moment)[0].values()))  # noqa
    assert at("3") == {"codere": 2.10, "bwin": 1.90}
    assert at("cierre")["codere"] == 2.40 and at("primera")["codere"] == 2.10
    assert arch.lines_at(m["home_id"], m["away_id"], day, "6")[0] == {}        # nothing seen yet 6 h before
    assert arch.size() == {"matches": 1, "lines": 2, "prices": 3}


def test_simulation_replays_with_real_results_and_no_peeking(league, tmp_path):
    from oddsbot import simulate
    from oddsbot.archive import Archive
    from oddsbot.model import ModelSettings
    from oddsbot.streaks import Resolver, gather
    snap, _ = league
    arch = Archive(str(tmp_path / "a.sqlite"))
    st = StreakSettings(list_min_ev=-1.0, max_est_odds=10, min_hit_rate=0.0, max_odds=50)
    eids = sorted(snap.matches)[-6:]
    for eid in eids:
        quotes, start = _past_match_quotes(snap, eid, 9.5, 2.50, 1.50)
        arch.record(*gather(quotes, Resolver(snap, st), start - timedelta(hours=6)), now=start.timestamp() - 5 * 3600)
    picks, replayed = simulate.run(arch, snap, st, ModelSettings(), None, "3")
    assert replayed == len(eids) and len(picks) == len(eids)
    for sp in picks:
        eid = next(e for e in eids if snap.matches[e]["home_id"] == sp.pick.home_id
                   and snap.matches[e]["away_id"] == sp.pick.away_id
                   and abs(snap.matches[e]["ts"] - sp.pick.start.timestamp()) < 60)
        real = snap.team_match[(eid, sp.pick.home_id)][SHOTS]
        assert sp.actual == real and sp.result == int(real >= 10)
        assert sp.profit == (sp.pick.stake * 1.5 if sp.result else -sp.pick.stake)
        # the streak only counts matches played before that one
        before = [r for r in snap.team_series[sp.pick.home_id] if r["ts"] < snap.matches[eid]["ts"]][:20]
        assert sp.pick.hits == sum(r[SHOTS] >= 10 for r in before) and sp.pick.n == len(before)
    text = plain(simulate.format_report(picks, replayed, st, "3"))
    assert "Simulación con 6 partidos" in text and "Total:" in text and "3 h antes" in text
    cmp_text = plain(simulate.compare(arch, snap, StreakSettings(), ModelSettings(), None, "3"))
    assert "← ahora" in cmp_text and 5 <= cmp_text.count("/20 ·") <= 6 and "Pocos datos" in cmp_text
    assert "Ningún pick" in simulate.format_report([], 0, st, "cierre")


def test_team_fouls_committed_market(league):
    snap, _ = league
    hot, _ = ladder(snap, 2, FOULS_COMMITTED)
    qs = [quote("codere", TEAM, "away", FOULS_COMMITTED, hot, 4.0), quote("paf", TEAM, "away", FOULS_COMMITTED, hot, 3.0)]
    picks = compute(qs, snap, StreakSettings(), NOW)
    assert len(picks) == 1 and picks[0].scope == TEAM and picks[0].stat == FOULS_COMMITTED
    assert picks[0].hits / picks[0].n >= 0.6
    assert f"Real Betis {picks[0].threshold}+ faltas cometidas" in plain(format_pick_alert(picks[0]))


def test_balance_details(tmp_path):
    from oddsbot.__main__ import button_handler
    store = Store(str(tmp_path / "p.sqlite"))
    done = _pick(datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc), best=2.40, stake=15, sid=1)
    lost = _pick(datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc), best=2.00, stake=10, sid=2)
    waiting = _pick(datetime.now(timezone.utc) + timedelta(days=1), best=1.80, stake=10, sid=3)
    store.track_picks([done, lost, waiting], "list")
    store.settle(f"list|{done.market_key()}", 1, 12)
    store.settle(f"list|{lost.market_key()}", 0, 8)
    answer, buttons, msgs = asyncio.run(button_handler(store)("detail:all"))
    text = plain("\n".join(msgs))
    assert buttons is None and "detalle" in answer
    assert "Pendientes de comprobar (1)" in text and "10 € a 1,80 (Codere)" in text
    assert "19/12  +11 €" in text and "✅ Real Betis 10+ remates (hizo 12) · 15 € a 2,40 → +21 €" in text
    assert "❌ Real Betis 10+ remates (hizo 8) · 10 € a 2,00 → −10 €" in text
    mine = plain("\n".join(asyncio.run(button_handler(store)("detail:mine"))[2]))
    assert "Todavía nada" in mine
    store.mark_bet(store.pick_id("list", done), True)
    mine = plain("\n".join(asyncio.run(button_handler(store)("detail:mine"))[2]))
    assert "+21 €" in mine and "1,80" not in mine


def test_telegram_sends_the_extra_messages_of_a_button(monkeypatch):
    import json as _json
    from oddsbot.notify import Telegram

    class Resp:
        def __init__(self, data, code=200):
            self.status_code, self._data, self.text = code, data, _json.dumps(data)

        def json(self):
            return self._data

    class Client:
        def __init__(self):
            self.posts, self.calls = [], 0

        async def get(self, url, params=None, timeout=None):
            self.calls += 1
            if self.calls == 1:
                return Resp({"result": [{"update_id": 1, "callback_query": {
                    "id": "c1", "data": "detail:all", "message": {"message_id": 5, "chat": {"id": 42}}}}]})
            raise asyncio.CancelledError

        async def post(self, url, json=None):
            self.posts.append((url.rsplit("/", 1)[1], json))
            return Resp({"result": {"message_id": 9}})

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    client = Client()
    tg = Telegram(client)

    async def on_button(data, keyboard):
        return "ok", None, ["mensaje 1", "mensaje 2"]

    async def handler(text):
        return []

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(tg.poll_commands(handler, on_button))
    kinds = [k for k, _ in client.posts]
    assert kinds == ["answerCallbackQuery", "sendMessage", "sendMessage"]
    assert client.posts[1][1]["text"] == "mensaje 1"



def test_rules_per_league(league):
    import copy
    from oddsbot.streaks import Rules
    snap, _ = league
    snap = copy.deepcopy(snap)
    for t in snap.team_names:                                   # Athletic (1) and Betis (2) "play" in Serie A
        snap.team_league[t] = "ita.1" if t in (1, 2) else "esp.1"
    cfg = {"picks": {"min_hit_rate": 0.6}, "leagues": [
        {"name": "LaLiga", "espn": "esp.1"},
        {"name": "Serie A", "espn": "ita.1", "rules": {"min_hit_rate": 0.99, "stakes": [{"eur": 50}]}}]}
    rules = Rules.from_cfg(cfg)
    assert rules.get("esp.1").min_hit_rate == 0.6 and rules.get("ita.1").min_hit_rate == 0.99
    assert rules.get("ita.1").stake_levels == [[None, 50]]
    hot, _ = ladder(snap, 2)
    qs = [quote("codere", TEAM, "away", SHOTS, hot, 4.0), quote("bwin", TEAM, "away", SHOTS, hot, 3.5)]
    assert compute(qs, snap, StreakSettings(), NOW)                      # same rules everywhere: a pick
    assert compute(qs, snap, rules, NOW) == []                          # Serie A asks for 99 %: none
    relaxed = rules.with_league("ita.1", min_hit_rate=0.5)
    pk = compute(qs, snap, relaxed, NOW)[0]
    assert pk.league == "ita.1" and pk.stake == 50
    assert rules.get("ita.1").min_hit_rate == 0.99                      # the original is untouched
    assert "🇮🇹 Serie A" in format_pick_alert(pk)


def test_teams_are_matched_inside_their_league(league):
    import copy
    from oddsbot.streaks import Resolver
    snap, _ = league
    snap = copy.deepcopy(snap)
    snap.team_names[99] = "Real Betis B"                               # a look-alike in another league
    for t in snap.team_names:
        snap.team_league[t] = "fra.1" if t == 99 else "esp.1"
    res = Resolver(snap, StreakSettings(), {"LaLiga": "esp.1", "Ligue 1": "fra.1"})
    assert res.team("Real Betis", "LaLiga") == 2 and res.team("Real Betis", "Ligue 1") == 99
    assert res.team("Real Betis", "") in (2, 99)                        # unknown league: everything


def test_compare_per_league(league, tmp_path):
    import copy
    from oddsbot import simulate
    from oddsbot.archive import Archive
    from oddsbot.model import ModelSettings
    from oddsbot.streaks import Resolver, gather
    snap, _ = league
    snap = copy.deepcopy(snap)
    for t in snap.team_names:
        snap.team_league[t] = "eng.1" if t % 2 else "esp.1"
    arch = Archive(str(tmp_path / "a.sqlite"))
    st = StreakSettings(list_min_ev=-1.0, max_est_odds=10, min_hit_rate=0.0, max_odds=50)
    for eid in sorted(snap.matches)[-10:]:
        quotes, start = _past_match_quotes(snap, eid, 9.5, 2.50, 1.50)
        arch.record(*gather(quotes, Resolver(snap, st), start - timedelta(hours=6)), now=start.timestamp() - 5 * 3600)
    picks, replayed = simulate.run(arch, snap, st, ModelSettings(), None, "3")
    report = plain(simulate.format_report(picks, replayed, st, "3", show_picks=False))
    assert "🇪🇸 LaLiga" in report and "🏴 Premier" in report and "pocos datos" in report
    eng_only, n_eng = simulate.run(arch, snap, st, ModelSettings(), None, "3", league="eng.1")
    assert eng_only and all(p.pick.league == "eng.1" for p in eng_only) and n_eng < replayed
    cmp_text = plain(simulate.compare(arch, snap, StreakSettings(), ModelSettings(), None, "3"))
    assert cmp_text.count("← ahora") == 2 and "🇪🇸 LaLiga" in cmp_text and "🏴 Premier" in cmp_text


def test_benched_players_leave_the_list_and_the_balance(league, tmp_path, monkeypatch):
    from oddsbot import runner
    snap, _ = league
    soon = datetime.now(timezone.utc) + timedelta(hours=5)
    hot, _ = ladder(snap, 2)
    ev = Event("codere", "1", "Athletic Club", "Real Betis", soon, key="codere:1")
    quotes = [Quote(source=s, group=s, event=ev, stat=SHOTS, scope=TEAM, subject="away", subject_key="away",
                    line=hot, side=OVER, odds=o) for s, o in (("codere", 4.0), ("bwin", 1.30))]

    async def fake_collect(sources, cfg):
        return quotes

    lineup_out = {"on": False}

    async def fake_lineups(picks, history, minutes):
        for p in picks:                       # stands in for "ESPN says he is not in the XI"
            p.lineup = False if lineup_out["on"] else None

    monkeypatch.setattr(runner, "collect", fake_collect)
    monkeypatch.setattr(runner, "build_sources", lambda client, cfg: [])
    monkeypatch.setattr(runner, "add_lineups", fake_lineups)
    cfg = {"picks": {}, "daily_summary": {"enabled": False}, "calibration_path": str(tmp_path / "c.json")}
    store, tg, state = Store(str(tmp_path / "p.sqlite")), FakeTelegram(), BotState()
    asyncio.run(runner.run_cycle(None, cfg, store, tg, history=FakeHistory(snap), state=state))
    assert len(state.picks) == 1 and store.daily(mine=False)["pending"]["n"] == 1
    # line-up out, player on the bench: gone from /rachas and from "everything recommended"
    lineup_out["on"] = True
    sent = asyncio.run(runner.run_cycle(None, cfg, store, tg, history=FakeHistory(snap), state=state))
    assert sent == [] and state.picks == []
    assert store.daily(mine=False)["pending"]["n"] == 0
    # but a pick you bet stays in both balances
    pid = store.db.execute("SELECT rowid FROM picks WHERE kind='list'").fetchone()[0]
    store.mark_bet(pid, True)
    assert store.daily(mine=False)["pending"]["n"] == 1 and store.daily(mine=True)["pending"]["n"] == 1


def test_old_database_gets_the_benched_column(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.sqlite")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE picks (key TEXT PRIMARY KEY, kind TEXT, bet INTEGER, result INTEGER, kickoff INTEGER,"
               " stake REAL, odds REAL)")
    db.execute("INSERT INTO picks VALUES ('list|x', 'list', NULL, NULL, 0, 10, 2.0)")
    db.commit()
    db.close()
    store = Store(path)
    assert store.daily(mine=False)["pending"]["n"] == 1
