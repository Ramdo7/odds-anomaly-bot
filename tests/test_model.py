import math
from datetime import datetime, timedelta, timezone

import pytest

from oddsbot import backtest
from oddsbot.model import ModelSettings, PlayerModel, TeamModel, prob_at_least
from oddsbot.models import (CORNERS, FOULS_COMMITTED, FOULS_WON, OVER, PLAYER, SAVES, SHOTS, TEAM, Event,
                            Quote)
from oddsbot.notify import format_streak_alert, format_streak_list
from oddsbot.storage import Store
from oddsbot.streaks import StreakPick, StreakSettings, compute
from oddsbot.tracking import format_balance, settle_picks

from .synth import START_TS, build


@pytest.fixture(scope="module")
def league():
    return build()


# ---------------------------------------------------------------- distributions
@pytest.mark.parametrize("phi", [0.7, 1.0, 1.6])
def test_distributions_have_the_right_mean(phi):
    lam = 6.3
    mean = sum(prob_at_least(k, lam, phi) for k in range(1, 200))     # E[X] = sum P(X >= k)
    assert mean == pytest.approx(lam, rel=0.03)
    assert prob_at_least(0, lam, phi) == 1.0
    assert prob_at_least(3, lam, phi) > prob_at_least(4, lam, phi)


def test_overdispersion_fattens_the_tail():
    assert prob_at_least(12, 6.0, 1.8) > prob_at_least(12, 6.0, 1.0) > prob_at_least(12, 6.0, 0.7)


# ---------------------------------------------------------------- team model
def test_team_model_recovers_strengths(league):
    snap, truth = league
    tm = TeamModel(snap)
    errs = []
    for t in snap.team_names:
        for o in snap.team_names:
            if t != o:
                real = 13.5 * truth["att"][t] * truth["dfn"][o]
                errs.append(abs(tm.expected(SHOTS, t, o, True) / real - 1))
    assert sum(errs) / len(errs) < 0.12
    assert tm.mu[SHOTS][True] > tm.mu[SHOTS][False]          # home sides shoot more
    assert tm.phi[CORNERS] > 1.2 and 0.85 < tm.phi[SHOTS] < 1.15                            # corners vary more than Poisson


def test_venue_and_opponent_change_the_estimate(league):
    snap, truth = league
    tm = TeamModel(snap)
    best = max(truth["att"], key=truth["att"].get)
    leaky = max(truth["dfn"], key=truth["dfn"].get)
    tight = min((t for t in truth["dfn"] if t != best), key=truth["dfn"].get)
    easy = tm.prob(SHOTS, best, leaky, True, 15)
    hard = tm.prob(SHOTS, best, tight, False, 15)
    assert easy > hard + 0.15


def test_settings_from_config():
    ms = ModelSettings.from_cfg({"streaks": {"player_min_minutes": 70, "model": {"half_life_days": 90}}})
    assert (ms.half_life_days, ms.player_min_minutes, ms.prior_matches) == (90, 70, 5.0)


def test_player_fouls_won_follow_the_opponent(league):
    snap, truth = league
    tm = TeamModel(snap)
    pm = PlayerModel(snap, tm)
    dirty = max(truth["foul"], key=truth["foul"].get)
    clean = min(truth["foul"], key=truth["foul"].get)
    pid = next(p for p in snap.team_players[1])
    vs_dirty = pm.expected(FOULS_WON, pid, 1, dirty, True) if dirty != 1 else None
    vs_clean = pm.expected(FOULS_WON, pid, 1, clean, True) if clean != 1 else None
    if vs_dirty and vs_clean:
        assert vs_dirty > vs_clean
    assert pm.expected(SAVES, pid, 1, 2, True) == tm.expected(SAVES, 1, 2, True)


# ---------------------------------------------------------------- backtest
def test_backtest_model_beats_pure_streak(league):
    snap, _ = league
    rep = backtest.run(snap, StreakSettings(player_min_games=10), warmup_days=60)
    team_r, team_m = rep.scores[("equipos", "racha")], rep.scores[("equipos", "modelo")]
    assert rep.matches > 80 and team_r.n == team_m.n > 1000
    assert team_m.log_loss < team_r.log_loss
    pl_r, pl_m = rep.scores[("jugadores", "racha")], rep.scores[("jugadores", "modelo")]
    assert pl_m.n > 1000 and pl_m.log_loss < pl_r.log_loss
    text = backtest.format_report(rep)
    assert "EQUIPOS" in text and "JUGADORES" in text and "Calibración" in text and "Solo rachas" in text


# ---------------------------------------------------------------- picks with the model
NOW = datetime.fromtimestamp(START_TS, timezone.utc) + timedelta(days=800)
KICKOFF = NOW + timedelta(hours=8)


def quote(source, home, away, scope, subject, stat, line, odds):
    ev = Event(source, "1", home, away, KICKOFF, key=f"{source}:1")    # different keys on purpose
    return Quote(source=source, group=source, event=ev, stat=stat, scope=scope, subject=subject,
                 subject_key=subject.lower(), line=line, side=OVER, odds=odds)


def test_model_picks_one_match_one_line_per_market(league):
    snap, _ = league
    quotes = [quote("codere", "Athletic Bilbao", "Real Betis", TEAM, "away", SHOTS, 10.5, 2.10),
              quote("codere", "Athletic Bilbao", "Real Betis", TEAM, "away", SHOTS, 13.5, 3.40),
              quote("bwin", "Athletic Club", "Real Betis", TEAM, "away", SHOTS, 10.5, 2.25),
              quote("paf", "Athletic Club", "Betis", TEAM, "home", CORNERS, 4.5, 2.00),
              quote("winamax", "Athletic Club", "Real Betis", PLAYER, "I. Williams", FOULS_COMMITTED, 0.5, 1.90)]
    st = StreakSettings(list_min_ev=-1.0, min_games=5, player_min_games=5)
    picks = compute(quotes, snap, st, NOW)
    markets = {(p.scope, p.subject, p.stat) for p in picks}
    assert markets == {(TEAM, "Real Betis", SHOTS), (TEAM, "Athletic Club", CORNERS),
                       (PLAYER, "Iñaki Williams", FOULS_COMMITTED)}
    shots = next(p for p in picks if p.stat == SHOTS)
    assert shots.method == "model" and shots.p == shots.p_model and shots.expected > 0
    assert len({p.match_id for p in picks}) == 1                        # one match, whatever the names
    if shots.line == 10.5:
        assert shots.best_source == "bwin" and shots.other_odds == {"codere": 2.10}
    msgs = format_streak_list(picks, "Picks de hoy")
    assert msgs[0].count("⚽") == 1 and "Athletic Club - Real Betis" in msgs[0] and "mod " in msgs[0]
    alert = format_streak_alert(shots)
    assert "Modelo" in alert and "racha pura diría" in alert and "Racha:" in alert

    all_lines = compute(quotes, snap, StreakSettings(list_min_ev=-1.0, min_games=5, player_min_games=5,
                                                     best_line_only=False), NOW)
    assert len([p for p in all_lines if p.stat == SHOTS]) == 2


def test_require_streak_filter(league):
    snap, _ = league
    quotes = [quote("codere", "Athletic Club", "Real Betis", TEAM, "away", SHOTS, 25.5, 6.0)]   # never happens
    assert compute(quotes, snap, StreakSettings(require_streak=True), NOW) == []


# ---------------------------------------------------------------- tracking and /balance
def _past_pick(snap, eid, stat, line, odds, scope=TEAM, subject_id=None):
    m = snap.matches[eid]
    start = datetime.fromtimestamp(m["ts"], timezone.utc)
    sid = subject_id or m["home_id"]
    return StreakPick("k", "A", "B", start, scope, "X", stat, line, 10, 20, 2, 0.5, odds, "codere",
                      home_id=m["home_id"], away_id=m["away_id"], subject_id=sid,
                      team_id=m["home_id"], method="model")


def test_picks_are_tracked_and_settled(league, tmp_path):
    snap, _ = league
    store = Store(str(tmp_path / "bot.sqlite"))
    eid = max(snap.matches)
    m = snap.matches[eid]
    real = snap.team_match[(eid, m["home_id"])][SHOTS]
    won = _past_pick(snap, eid, SHOTS, real - 0.5, 2.0)                 # actual >= line: won
    lost = _past_pick(snap, eid, CORNERS, 30.5, 3.0)                    # impossible: lost
    ghost = _past_pick(snap, eid, SHOTS, 0.5, 1.5, scope=PLAYER, subject_id=999999)   # did not play
    assert store.track_picks([won, lost, ghost], "list") == 3
    assert store.track_picks([won], "list") == 0                       # already recorded
    store.track_picks([won], "push")
    assert settle_picks(store, snap) == 4
    s = store.picks_summary()
    assert (s[("list", "all")]["n"], s[("list", "all")]["won"], s[("list", "all")]["void"]) == (2, 1, 1)
    assert s[("list", "all")]["profit"] == pytest.approx(1.0 - 1.0)
    assert s[("push", "all")]["profit"] == pytest.approx(1.0)
    text = format_balance(s, 0.10, 0.70)
    assert "2 liquidados" in text and "1 aciertos (50%)" in text and "anulados (no jugó): 1" in text
    assert "Cuota est 1,60-2,00: 2 liquidados" in text                # p = 0.5 -> estimated odds 2.00
    assert "Aún no hay" in format_balance({}, 0.1, 0.7)


def test_tune_prints_the_best_settings(league):
    snap, _ = league
    text = backtest.tune(snap, StreakSettings(), ModelSettings())
    assert "Mejor: half_life_days:" in text and "racha pura" in text


# ---------------------------------------------------------------- one full cycle
class FakeHistory:
    def __init__(self, snap):
        self.snap = snap

    async def sync(self):
        return 0

    def snapshot(self):
        return self.snap

    def counts(self):
        return {"with_stats": len(self.snap.matches)}


class FakeTelegram:
    enabled = True

    def __init__(self):
        self.sent = []

    async def send(self, text, buttons=None):
        self.sent.append(text)
        self.buttons = buttons
        return len(self.sent)


def test_cycle_pushes_tracks_and_answers_balance(league, tmp_path, monkeypatch):
    import asyncio

    from oddsbot import runner
    from oddsbot.__main__ import command_handler

    snap, _ = league
    future = datetime.now(timezone.utc) + timedelta(hours=5)
    ev = Event("codere", "1", "Athletic Club", "Real Betis", future, key="sr:9")
    quotes = [Quote(source="codere", group="codere", event=ev, stat=SHOTS, scope=TEAM, subject="away",
                    subject_key="away", line=6.5, side=OVER, odds=7.5)]   # a huge price: pushed

    async def fake_collect(sources, cfg):
        return quotes

    monkeypatch.setattr(runner, "collect", fake_collect)
    monkeypatch.setattr(runner, "build_sources", lambda client, cfg: [])
    cfg = {"anomalies": False, "streaks": {"min_games": 5, "max_odds": 8.0}, "thresholds_obj": None,
           "daily_summary": {"enabled": False}}
    store = Store(str(tmp_path / "bot.sqlite"))
    tg = FakeTelegram()
    state = runner.BotState()
    asyncio.run(runner.run_cycle(None, cfg, store, tg, history=FakeHistory(snap), state=state))
    assert len(state.picks) == 1 and state.picks[0].ev > 0.7
    assert len(tg.sent) == 1 and "PICK" in tg.sent[0]
    assert tg.buttons and tg.buttons[0][0][1].startswith("bet:")          # the "Apostado" button
    s = store.picks_summary()
    assert s[("list", "all")]["pending"] == 1 and s[("push", "all")]["pending"] == 1
    asyncio.run(runner.run_cycle(None, cfg, store, tg, history=FakeHistory(snap), state=state))
    assert len(tg.sent) == 1                                     # not pushed twice
    answer = asyncio.run(command_handler(cfg, state, store)("/balance"))[0]
    assert "Balance de picks" in answer and "Pendientes: 1" in answer

    # same pick, but alerts limited to estimated odds that it does not meet: listed, not pushed
    strict = {**cfg, "streaks": {**cfg["streaks"], "alert_max_est_odds": 1.0}}
    store2, tg2 = Store(str(tmp_path / "bot2.sqlite")), FakeTelegram()
    asyncio.run(runner.run_cycle(None, strict, store2, tg2, history=FakeHistory(snap), state=state))
    assert tg2.sent == [] and ("push", "all") not in store2.picks_summary()


def test_goalkeeper_is_not_pulled_toward_an_average_player(league):
    import copy
    snap, _ = league
    snap = copy.deepcopy(snap)
    gk = 1999
    for eid, m in snap.matches.items():
        if m["home_id"] == 1 or m["away_id"] == 1:
            row = {"event_id": eid, "player_id": gk, "team_id": 1, "ts": m["ts"], "name": "Unai Simón",
                   "minutes": 90, SHOTS: 0, "shots_on_target": 0, FOULS_WON: 0, FOULS_COMMITTED: 0}
            snap.player_rows[gk].insert(0, row)
    snap.player_rows[gk].sort(key=lambda r: -r["ts"])
    tm = TeamModel(snap)
    pm = PlayerModel(snap, tm)
    assert pm.prob(FOULS_COMMITTED, gk, 1, 2, True, 1) < 0.04       # was ~15 % with a league-average prior
    busy = max(snap.team_players[1], key=lambda p: sum(r[FOULS_COMMITTED] for r in snap.player_rows[p]))
    assert pm.prob(FOULS_COMMITTED, busy, 1, 2, True, 1) > 0.5


def test_backtest_reports_rare_events(league):
    snap, _ = league
    text = backtest.format_report(backtest.run(snap, StreakSettings(player_min_games=10), warmup_days=60))
    assert "Sucesos raros" in text


def test_max_estimated_odds(league):
    snap, _ = league
    quotes = [quote("codere", "Athletic Club", "Real Betis", TEAM, "away", SHOTS, line, 9.0) for line in (6.5, 17.5)]
    picks = compute(quotes, snap, StreakSettings(min_games=5, max_odds=10, max_est_odds=2.0, best_line_only=False), NOW)
    assert picks and all(p.est_odds <= 2.0 for p in picks) and {p.line for p in picks} == {6.5}
