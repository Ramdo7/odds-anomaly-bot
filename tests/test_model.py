import pytest

from oddsbot import backtest
from oddsbot.model import ModelSettings, PlayerModel, TeamModel, prob_at_least
from oddsbot.models import CORNERS, FOULS_COMMITTED, FOULS_WON, SAVES, SHOTS
from oddsbot.streaks import StreakSettings

from .synth import build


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
def test_tune_prints_the_best_settings(league):
    snap, _ = league
    text = backtest.tune(snap, StreakSettings(), ModelSettings())
    assert "Mejor: half_life_days:" in text and "racha pura" in text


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


