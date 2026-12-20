"""Recalibration, market mix, CLV, 'Apostado' button, line-ups, several leagues, anomaly filters,
daily summary, staking, bwin total fouls."""
import asyncio
import math
import random
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from oddsbot import backtest
from oddsbot.calibration import Calibration, fit_platt, log_loss
from oddsbot.history import parse_lineup
from oddsbot.model import ModelSet, TeamModel, player_stat
from oddsbot.models import (CORNERS, FOULS_COMMITTED, FOULS_TOTAL, FOULS_WON, OVER, PLAYER, SHOTS, TEAM,
                            UNDER, Event, Quote)
from oddsbot.names import team_similarity
from oddsbot.notify import bet_buttons, format_streak_alert, format_streak_list, suggested_stake
from oddsbot.runner import (BotState, add_lineups, check_pushed_lineups, filter_anomalies, get_models,
                            league_codes, maybe_daily_summary)
from oddsbot.storage import Store
from oddsbot.streaks import StreakPick, StreakSettings, blend, compute, player_values
from oddsbot.tracking import format_balance, settle_picks

from .synth import START_TS, build
from .test_model import FakeTelegram, quote, NOW


@pytest.fixture(scope="module")
def league():
    return build()


# ---------------------------------------------------------------- team names in Spanish
@pytest.mark.parametrize("bookmaker,espn,wrong", [
    ("Bolonia", "Bologna", "Lecce"), ("Nápoles", "Napoli", "Parma"), ("Inter", "Internazionale", "AC Milan"),
    ("AC Milán", "AC Milan", "Internazionale"), ("Marsella", "Marseille", "Lyon"), ("PSG", "Paris Saint-Germain", "Paris FC"),
    ("París FC", "Paris FC", "Paris Saint-Germain"), ("Niza", "Nice", "Lens"), ("Estrasburgo", "Strasbourg", "Lorient"),
    ("Bayern Múnich", "Bayern Munich", "Borussia Dortmund"), ("Colonia", "FC Cologne", "Mainz"),
    ("Eintracht Fráncfort", "Eintracht Frankfurt", "SC Freiburg"), ("Brighton", "Brighton & Hove Albion", "Brentford"),
    ("Man Utd", "Manchester United", "Manchester City"), ("Athletic Bilbao", "Athletic Club", "Atlético Madrid"),
])
def test_foreign_team_names(bookmaker, espn, wrong):
    assert team_similarity(bookmaker, espn) >= 75
    assert team_similarity(bookmaker, espn) > team_similarity(bookmaker, wrong) + 5


# ---------------------------------------------------------------- bwin total fouls
def test_total_fouls_are_committed_plus_won(league):
    snap, _ = league
    pid = next(iter(snap.team_players[1]))
    row = snap.player_rows[pid][0]
    assert player_stat(row, FOULS_TOTAL) == row[FOULS_COMMITTED] + row[FOULS_WON]
    st = StreakSettings(player_min_games=5)
    assert player_values(snap, pid, FOULS_TOTAL, st)[0] == player_values(snap, pid, FOULS_COMMITTED, st)[0] + \
        player_values(snap, pid, FOULS_WON, st)[0]
    models = ModelSet(snap)
    tot = models.expected(PLAYER, FOULS_TOTAL, pid, 1, 2, True)
    parts = models.expected(PLAYER, FOULS_COMMITTED, pid, 1, 2, True) + models.expected(PLAYER, FOULS_WON, pid, 1, 2, True)
    assert tot == pytest.approx(parts)
    assert models.prob(PLAYER, FOULS_TOTAL, pid, 1, 2, True, 2) > models.prob(PLAYER, FOULS_COMMITTED, pid, 1, 2, True, 2)


# ---------------------------------------------------------------- recalibration
def _overconfident_bins(seed=3, n=20000):
    """The 'model' says p, reality is closer to 50 %: p_true = sigmoid(0.7 * logit(p))."""
    rng = random.Random(seed)
    bins = {}
    for _ in range(n):
        x = rng.uniform(-3, 3)
        y = rng.random() < 1 / (1 + math.exp(-0.7 * x))
        key = round(x * 20) / 20
        cell = bins.setdefault(key, [0, 0])
        cell[0] += 1
        cell[1] += y
    return bins


def test_platt_fit_finds_overconfidence():
    bins = _overconfident_bins()
    a, b = fit_platt(bins)
    assert b == pytest.approx(0.7, abs=0.05) and abs(a) < 0.05
    assert log_loss(bins, a, b) < log_loss(bins)


def test_calibration_is_validated_on_newer_matches(tmp_path):
    rep = SimpleNamespace(bins={(0, "jugadores", SHOTS): _overconfident_bins(1),
                                (1, "jugadores", SHOTS): _overconfident_bins(2)})
    cal = Calibration.fit(rep)
    assert "jugadores|shots" in cal.params and "jugadores|*" in cal.params
    assert cal.apply("jugadores", SHOTS, 0.85) < 0.82                       # pulled toward 50 %
    assert cal.apply("equipos", SHOTS, 0.85) == 0.85                        # nothing fitted for teams
    cal.save(str(tmp_path / "c.json"))
    again = Calibration.load(str(tmp_path / "c.json"))
    assert again.params == cal.params and Calibration.load(str(tmp_path / "missing.json")) is None


def test_calibration_from_a_backtest(league):
    snap, _ = league
    cal, text = backtest.calibrate(snap, StreakSettings(player_min_games=10), backtest.ModelSettings())
    assert "Recalibración" in text and "mitad reciente" in text
    assert all(len(v) == 2 for v in cal.params.values())


# ---------------------------------------------------------------- several leagues
def test_team_ratings_are_per_league(league):
    import copy
    snap, _ = league
    snap = copy.deepcopy(snap)
    for series in snap.team_series.values():           # teams 1-5 "play" in another league
        for r in series:
            r["league"] = "eng.1" if r["team_id"] <= 5 else "esp.1"
    for t in snap.team_names:
        snap.team_league[t] = "eng.1" if t <= 5 else "esp.1"
    eng = TeamModel(snap, league="eng.1")
    esp = TeamModel(snap, league="esp.1")
    assert set(eng.att[SHOTS]) <= {1, 2, 3, 4, 5} and not set(esp.att[SHOTS]) & {1, 2, 3, 4, 5}
    models = ModelSet(snap)
    assert models.team_model(models.league_of(1)) is models.team_model("eng.1")


def test_league_codes():
    cfg = {"leagues": [{"name": "LaLiga", "espn": "esp.1"}, {"name": "Serie A", "espn": "ita.1"}]}
    assert league_codes(cfg) == {"LaLiga": "esp.1", "Serie A": "ita.1"}


# ---------------------------------------------------------------- mixing with the market
def test_blend():
    assert blend(0.6, None, 0.4) == 0.6 and blend(0.6, 0.4, 0) == 0.6
    assert 0.4 < blend(0.6, 0.4, 0.4) < 0.6
    assert blend(0.6, 0.4, 0.5) == pytest.approx(0.5)


def test_market_opinion_lowers_an_optimistic_model(league):
    snap, _ = league
    qs = [quote("bwin", "Athletic Club", "Real Betis", TEAM, "away", SHOTS, 10.5, 2.25),
          quote("codere", "Athletic Club", "Real Betis", TEAM, "away", SHOTS, 10.5, 1.60)]
    base = dict(list_min_ev=-1.0, min_games=5, player_min_games=5)
    alone = compute(qs, snap, StreakSettings(**base), NOW)[0]
    mixed = compute(qs, snap, StreakSettings(market_weight=0.4, **base), NOW)[0]
    assert alone.p_market == pytest.approx((1 / 1.60) / 1.08)        # Codere's price, margin removed
    if alone.p_model > alone.p_market:
        assert alone.p_market < mixed.p < alone.p_model
    assert "Otras casas" in format_streak_alert(mixed)
    # with an under price the margin comes from the bookmaker itself
    qs.append(Quote(source="codere", group="codere", event=qs[1].event, stat=SHOTS, scope=TEAM,
                    subject="away", subject_key="away", line=10.5, side=UNDER, odds=2.20))
    two_way = compute(qs, snap, StreakSettings(market_weight=0.4, **base), NOW)[0]
    assert two_way.p_market == pytest.approx((1 / 1.60) / (1 / 1.60 + 1 / 2.20))


def test_prices_for_the_closing_line(league):
    snap, _ = league
    qs = [quote("bwin", "Athletic Club", "Real Betis", TEAM, "away", SHOTS, 10.5, 2.25),
          quote("codere", "Athletic Club", "Real Betis", TEAM, "away", SHOTS, 10.5, 2.10)]
    picks = compute(qs, snap, StreakSettings(list_min_ev=-1.0, min_games=5), NOW)
    assert picks.prices[picks[0].key()] == 2.25


# ---------------------------------------------------------------- tracking: CLV and bets
def _pick(start, odds=2.0, p=0.55, scope=TEAM, sid=7, league="esp.1"):
    return StreakPick("k", "Athletic Club", "Real Betis", start, scope, "X", SHOTS, 10.5, 12, 20, 2, p, odds,
                      "bwin", home_id=1, away_id=2, subject_id=sid, team_id=1, method="model", league=league)


def test_closing_line_value_and_bets(tmp_path):
    store = Store(str(tmp_path / "bot.sqlite"))
    start = datetime.now(timezone.utc) + timedelta(hours=3)
    pk = _pick(start)
    store.track_picks([pk], "list")
    assert store.update_pick_closing({pk.key(): 1.80}) == 1               # the price dropped: good sign
    store.db.execute("UPDATE picks SET kickoff=?", (int(start.timestamp()) - 6 * 3600,))   # match played
    s = store.picks_summary()[("list", "all")]
    assert s["clv_n"] == 1 and s["clv"] == pytest.approx(2.0 / 1.80 - 1) and s["clv_pos"] == 1
    assert "CLV medio +11,1%" in format_balance(store.picks_summary(), 0.1, 0.25)
    store.track_picks([pk], "push")
    pid = store.pick_id("push", pk)
    assert store.mark_bet(pid, True)["bet"] == 1
    assert ("bet", "all") in store.picks_summary()
    assert "Tus apuestas" in format_balance(store.picks_summary(), 0.1, 0.25)
    store.mark_bet(pid, False)
    assert ("bet", "all") not in store.picks_summary()
    assert bet_buttons(pid, False)[0][0][1] == f"bet:{pid}" and bet_buttons(pid, True)[0][0][1] == f"unbet:{pid}"


def test_old_database_gets_the_new_columns(tmp_path):
    path = str(tmp_path / "old.sqlite")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE picks (key TEXT PRIMARY KEY, kind TEXT, method TEXT, kickoff INTEGER, match TEXT, "
               "home_id INTEGER, away_id INTEGER, scope TEXT, subject_id INTEGER, team_id INTEGER, subject TEXT, "
               "stat TEXT, line REAL, p REAL, odds REAL, source TEXT, ev REAL, first_seen INTEGER, "
               "last_odds REAL, last_seen INTEGER, result INTEGER, actual INTEGER, settled_at INTEGER)")
    db.execute("INSERT INTO picks (key, kind, p, odds, first_seen, kickoff) VALUES ('a', 'list', 0.5, 2.0, 1, 1)")
    db.commit()
    db.close()
    store = Store(path)
    cols = {r["name"] for r in store.db.execute("PRAGMA table_info(picks)")}
    assert {"close_odds", "bet", "mkey", "lineup_warned", "league"} <= cols
    assert store.db.execute("SELECT COUNT(*) FROM picks").fetchone()[0] == 1          # nothing lost


def test_button_handler(tmp_path):
    from oddsbot.__main__ import button_handler
    store = Store(str(tmp_path / "bot.sqlite"))
    pk = _pick(datetime.now(timezone.utc) + timedelta(hours=3))
    store.track_picks([pk], "push")
    pid = store.pick_id("push", pk)
    answer, buttons = asyncio.run(button_handler(store)(f"bet:{pid}"))
    assert "Apuntado" in answer and buttons[0][0][1] == f"unbet:{pid}"
    answer, buttons = asyncio.run(button_handler(store)(f"unbet:{pid}"))
    assert buttons[0][0][1] == f"bet:{pid}"
    assert asyncio.run(button_handler(store)("rubbish"))[1] is None


def test_total_fouls_settle(league, tmp_path):
    snap, _ = league
    store = Store(str(tmp_path / "bot.sqlite"))
    eid = max(snap.matches)
    m = snap.matches[eid]
    prow = next(r for r in snap.event_players[eid] if r["team_id"] == m["home_id"])
    total = prow[FOULS_COMMITTED] + prow[FOULS_WON]
    pk = StreakPick("k", "A", "B", datetime.fromtimestamp(m["ts"], timezone.utc), PLAYER, "X", FOULS_TOTAL,
                    total - 0.5, 10, 20, 2, 0.5, 2.0, "bwin", home_id=m["home_id"], away_id=m["away_id"],
                    subject_id=prow["player_id"], team_id=prow["team_id"], method="model")
    store.track_picks([pk], "list")
    settle_picks(store, snap)
    row = store.db.execute("SELECT result, actual FROM picks").fetchone()
    assert (row["result"], row["actual"]) == (1, total)


# ---------------------------------------------------------------- line-ups
def _espn_rosters(starters: list[int], bench: list[int]) -> dict:
    roster = [{"athlete": {"id": str(i)}, "starter": True} for i in starters]
    roster += [{"athlete": {"id": str(i)}, "starter": False} for i in bench]
    return {"rosters": [{"roster": roster[: len(roster) // 2]}, {"roster": roster[len(roster) // 2:]}]}


def test_parse_lineup():
    assert parse_lineup({"rosters": [{"team": {}}, {"team": {}}]}) is None        # not announced yet
    lineup = parse_lineup(_espn_rosters(list(range(1, 23)), [50, 51]))
    assert lineup[1] is True and lineup[50] is False


class FakeLineups:
    def __init__(self, lineup):
        self.lineup_data = lineup

    async def lineup(self, league, home_id, away_id, kickoff):
        return self.lineup_data


def test_player_picks_get_their_lineup_and_warnings(tmp_path):
    soon = datetime.now(timezone.utc) + timedelta(minutes=50)
    starter, benched = _pick(soon, scope=PLAYER, sid=7), _pick(soon, scope=PLAYER, sid=8)
    later = _pick(soon + timedelta(hours=5), scope=PLAYER, sid=7)
    hist = FakeLineups({7: True, 8: False})
    asyncio.run(add_lineups([starter, benched, later], hist, 90))
    assert (starter.lineup, benched.lineup, later.lineup) == (True, False, None)
    assert "🪑" in format_streak_list([benched], "t")[0] and "NO es titular" in format_streak_alert(benched)
    store, tg = Store(str(tmp_path / "bot.sqlite")), FakeTelegram()
    store.track_picks([starter, benched], "push")
    asyncio.run(check_pushed_lineups(store, hist, tg, 90))
    assert len(tg.sent) == 1 and "NO es titular" in tg.sent[0]
    asyncio.run(check_pushed_lineups(store, hist, tg, 90))
    assert len(tg.sent) == 1                                     # warned only once


# ---------------------------------------------------------------- anomaly filters
def test_anomaly_filters(league):
    snap, _ = league
    ev = Event("bwin", "1", "Athletic Club", "Real Betis", NOW + timedelta(hours=5), league="LaLiga")
    q = lambda odds, line=10.5: Quote(source="bwin", group="bwin", event=ev, stat=SHOTS, scope=TEAM,  # noqa
                                      subject="away", subject_key="away", line=line, side=OVER, odds=odds)
    A = lambda quote_, refs: SimpleNamespace(quote=quote_, refs=refs)                               # noqa
    cfg = {"streaks": {}, "leagues": [{"name": "LaLiga", "espn": None}]}
    models = ModelSet(snap)
    one_ref = A(q(2.0), {"codere": 0.5})
    long_odds = A(q(9.25, 25.5), {"codere": 0.2, "paf": 0.2})
    model_says_no = A(q(1.05), {"codere": 0.98, "paf": 0.98})
    ok = A(q(4.5, 6.5), {"codere": 0.5, "paf": 0.5})
    kept = filter_anomalies([one_ref, long_odds, model_says_no, ok], cfg, snap, models)
    assert kept == [ok]


# ---------------------------------------------------------------- staking and daily summary
def test_suggested_stake():
    staking = {"bankroll": 100, "kelly_fraction": 0.25, "max_stake_pct": 0.03}
    amount, frac = suggested_stake(0.6, 2.0, staking)          # Kelly 20 % -> a quarter: 5 % -> capped at 3 %
    assert (amount, frac) == (3.0, 0.03)
    amount, frac = suggested_stake(0.55, 2.0, staking)         # Kelly 10 % -> 2.5 %
    assert amount == pytest.approx(2.5)
    assert suggested_stake(0.4, 2.0, staking) is None and suggested_stake(0.6, 2.0, None) is None
    assert "Importe sugerido" in format_streak_alert(_pick(NOW, odds=2.0, p=0.6), staking)


def test_daily_summary_is_sent_once(tmp_path, monkeypatch):
    from oddsbot import runner
    store, tg = Store(str(tmp_path / "bot.sqlite")), FakeTelegram()
    cfg = {"daily_summary": {"enabled": True, "hour": 0}, "streaks": {}}
    today = datetime.now(timezone.utc) + timedelta(hours=2)
    asyncio.run(maybe_daily_summary(cfg, store, tg, [_pick(today, odds=3.0, p=0.5)]))
    asyncio.run(maybe_daily_summary(cfg, store, tg, []))
    assert len(tg.sent) == 1 and "Resumen del" in tg.sent[0]


def test_models_are_cached_until_the_history_changes(league, tmp_path):
    snap, _ = league
    hist = SimpleNamespace(version=1)
    state = BotState()
    cfg = {"streaks": {}, "calibration_path": str(tmp_path / "none.json")}
    m1 = get_models(cfg, snap, hist, state)
    assert get_models(cfg, snap, hist, state) is m1
    hist.version = 2
    assert get_models(cfg, snap, hist, state) is not m1


def test_suspended_prices_are_dropped(monkeypatch):
    from oddsbot import runner
    ev = Event("codere", "1", "A", "B", NOW + timedelta(hours=5), sr_id=1)
    ev2 = Event("bwin", "2", "A", "B", NOW + timedelta(hours=5), sr_id=1)
    mk = lambda e, line, odds: Quote(source=e.source, group=e.source, event=e, stat=SHOTS, scope=TEAM,  # noqa
                                     subject="home", subject_key="home", line=line, side=OVER, odds=odds)
    good, bad, flat = mk(ev, 10.5, 2.0), mk(ev, 11.5, 0.0), mk(ev2, 12.5, 1.0)

    async def fake_events(src, cfg):
        return [ev] if src.name == "codere" else [ev2]

    async def fake_quotes(src, event):
        return [good, bad] if src.name == "codere" else [flat]

    monkeypatch.setattr(runner, "_events_for", fake_events)
    monkeypatch.setattr(runner, "_quotes_for", fake_quotes)
    sources = [SimpleNamespace(name="codere", group="codere"), SimpleNamespace(name="bwin", group="bwin")]
    quotes = asyncio.run(runner.collect(sources, {"leagues": []}))
    assert quotes == [good]
