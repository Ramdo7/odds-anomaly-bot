
from oddsbot.detector import ERROR, VALUE, Thresholds, detect
from oddsbot.matching import assign_event_keys, assign_player_keys
from oddsbot.models import FOULS_WON
from oddsbot.notify import format_alert
from oddsbot.sources import bwin, codere, paf, winamax

from .fixtures import (BWIN_FIXTURE_VIEW, BWIN_FIXTURES, CODERE_EVENTS, CODERE_GAMES,
                       PAF_BETOFFERS, PAF_LISTVIEW, WINAMAX_STATE)

CLIENT = None   # parsers never use the client


def all_quotes():
    c_ev = codere.parse_events(CODERE_EVENTS)[0]
    p_ev = paf.parse_events(PAF_LISTVIEW)[0]
    w_ev = winamax.parse_events(WINAMAX_STATE, 36)[0]
    b_ev = bwin.parse_events(BWIN_FIXTURES)[0]
    assign_event_keys([c_ev, p_ev, w_ev, b_ev])
    assert c_ev.key == p_ev.key == w_ev.key == b_ev.key == "sr:72478780"
    qs = (codere.parse_games(codere.Codere(CLIENT, {}), c_ev, CODERE_GAMES)
          + paf.parse_betoffers(paf.Paf(CLIENT, {}), p_ev, PAF_BETOFFERS)
          + winamax.parse_match(winamax.Winamax(CLIENT, {}), w_ev, WINAMAX_STATE)
          + bwin.parse_fixture(bwin.Bwin(CLIENT, {}), b_ev, BWIN_FIXTURE_VIEW))
    assign_player_keys(qs)
    return qs


def test_player_names_link_across_books():
    qs = all_quotes()
    moro_keys = {q.subject_key for q in qs if "moro" in q.subject.lower()}
    assert moro_keys == {"raul moro"}


def test_oroz_codere_flagged_against_winamax_ladder():
    alerts = detect(all_quotes(), Thresholds())
    oroz = [a for a in alerts if a.quote.source == "codere" and a.quote.stat == FOULS_WON]
    assert len(oroz) == 1
    a = oroz[0]
    assert a.level == VALUE                    # +44 %: value, not a "probable error"
    assert 0.70 < a.fair_p < 0.75
    assert 0.38 < a.ev < 0.50
    msg = format_alert(a)
    assert "Aimar Oroz" in msg and "2+ faltas recibidas" in msg and "2.00" in msg


def test_osasuna_shots_codere_not_flagged():
    # Codere 10+ shots @2.10 vs Paf fair 37.5 % -> negative EV, no alert
    alerts = detect(all_quotes(), Thresholds())
    assert not [a for a in alerts if a.quote.source == "codere" and a.quote.subject == "away"
                and a.quote.line == 9.5]


def test_error_level_for_huge_gap():
    qs = all_quotes()
    for q in qs:
        if q.source == "codere" and q.stat == FOULS_WON and q.subject == "Aimar Oroz":
            q.odds = 3.5
    alerts = detect(qs, Thresholds())
    a = [a for a in alerts if a.quote.subject == "Aimar Oroz" and a.quote.source == "codere"][0]
    assert a.level == ERROR
