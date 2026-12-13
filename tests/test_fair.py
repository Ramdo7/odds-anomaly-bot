from oddsbot.fair import LadderPoint, devig_two_way, expected_value, fit_ladder, poisson_sf


def test_devig_two_way_paf_osasuna_shots():
    # Paf, Osasuna over/under 9.5 shots: 2.40 / 1.44 -> 37.5 %
    assert abs(devig_two_way(2.40, 1.44) - 0.375) < 1e-3


def test_poisson_sf():
    assert poisson_sf(0, 3.0) == 1.0
    assert abs(poisson_sf(1, 2.0) - (1 - 0.1353352832)) < 1e-9
    # P(X >= 10 | lambda 8.5) ~ 0.347 (example used in the method explanation)
    assert abs(poisson_sf(10, 8.5) - 0.347) < 0.002


def test_fit_ladder_oroz_winamax():
    ladder = [(1, 1.03), (2, 1.32), (3, 1.98), (4, 3.4), (5, 7.0), (6, 15.0)]
    fit = fit_ladder([LadderPoint(k, 1 / o, False) for k, o in ladder])
    assert fit is not None
    assert 2.4 < fit.lam < 2.9
    assert 1.02 < fit.margin < 1.10
    fair_2plus = (1 / 1.32) / fit.margin
    assert 0.70 < fair_2plus < 0.75
    assert 0.38 < expected_value(2.00, fair_2plus) < 0.50   # Codere 2.00 -> ~+44 %


def test_fit_needs_two_thresholds():
    assert fit_ladder([LadderPoint(2, 0.5, False)]) is None
