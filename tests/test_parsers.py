import json


from oddsbot.models import CORNERS, FOULS_COMMITTED, FOULS_WON, MATCH, PLAYER, SHOTS, TEAM
from oddsbot.sources import bwin, codere, paf, winamax
from oddsbot.sources.base import parse_over_under, parse_plus

from .fixtures import (BWIN_FIXTURE_VIEW, BWIN_FIXTURES, CODERE_EVENTS, CODERE_GAMES,
                       PAF_BETOFFERS, PAF_LISTVIEW, WINAMAX_STATE)

CLIENT = None   # parsers never use the client


def by(quotes, **kw):
    return [q for q in quotes if all(getattr(q, k) == v for k, v in kw.items())]


def test_label_helpers():
    assert parse_over_under("Más de 9,5") == ("over", 9.5)
    assert parse_over_under("Menos 29.5") == ("under", 29.5)
    assert parse_over_under("Entre 9 y 11") is None
    assert parse_plus("12+") == 11.5
    assert parse_plus("19+ tiros") == 18.5


def test_codere():
    ev = codere.parse_events(CODERE_EVENTS, "LaLiga")[0]
    assert ev.sr_id == 72478780 and ev.start.hour == 20
    qs = codere.parse_games(codere.Codere(CLIENT, {}), ev, CODERE_GAMES)
    oroz = by(qs, subject="Aimar Oroz")[0]
    assert (oroz.stat, oroz.scope, oroz.line, oroz.odds) == (FOULS_WON, PLAYER, 1.5, 2.0)
    assert not by(qs, subject="Ante Budimir")           # header shots are ignored
    shots = by(qs, stat=SHOTS, scope=TEAM, subject="away")
    assert sorted(q.line for q in shots) == [8.5, 9.5, 10.5]
    assert len(by(qs, stat=CORNERS, scope=TEAM, subject="home")) == 2
    assert len(by(qs, stat=CORNERS, scope=MATCH)) == 2


def test_paf():
    ev = paf.parse_events(PAF_LISTVIEW, "LaLiga")[0]
    assert ev.sr_id is None and ev.home == "Real Madrid"
    qs = paf.parse_betoffers(paf.Paf(CLIENT, {}), ev, PAF_BETOFFERS)
    assert len(by(qs, stat=SHOTS, scope=TEAM, subject="away")) == 4
    moro = by(qs, subject="Raul Moro")[0]
    assert (moro.line, moro.odds) == (0.5, 1.48)
    assert len(by(qs, stat=CORNERS, scope=MATCH)) == 2      # 1st-half market skipped


def test_winamax_state_extraction_and_parse():
    # real pages define a second variable in the same <script>
    html = ('<script type="text/javascript">\n var PRELOADED_STATE = '
            + json.dumps(WINAMAX_STATE) + ';\n            var BETTING_CONFIGURATION = '
            + '{"SOCKET_IO_SERVER": "x"};\n        </script>')
    state = winamax.extract_state(html)
    ev = winamax.parse_events(state, 36, "LaLiga")[0]
    assert ev.sr_id == 72478780
    qs = winamax.parse_match(winamax.Winamax(CLIENT, {}), ev, state)
    oroz = by(qs, stat=FOULS_WON)
    assert len(oroz) == 6 and all(q.subject == "Aimar Oroz" for q in oroz)
    assert len(by(qs, stat=CORNERS, scope=TEAM, subject="home")) == 2   # "R. Madrid"
    assert len(by(qs, stat=SHOTS, scope=TEAM, subject="away")) == 2


def test_bwin():
    ev = bwin.parse_events(BWIN_FIXTURES, "LaLiga")[0]
    assert ev.sr_id == 72478780 and ev.away == "Osasuna"
    qs = bwin.parse_fixture(bwin.Bwin(CLIENT, {}), ev, BWIN_FIXTURE_VIEW)
    moro = by(qs, subject="Raúl Moro")[0]
    assert (moro.stat, moro.line, moro.odds) == (FOULS_COMMITTED, 1.5, 1.43)     # fouls committed (bwin support)
    assert sorted(q.line for q in by(qs, stat=SHOTS, subject="away")) == [5.5, 6.5]
    assert len(by(qs, stat=CORNERS, subject="home")) == 2
