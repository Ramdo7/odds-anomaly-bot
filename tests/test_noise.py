"""Cases taken from the first real run (19/12/2026), where the bot raised 1372 alerts."""
from datetime import datetime, timezone

from oddsbot.detector import Thresholds, detect
from oddsbot.models import FOULS_WON, OVER, PLAYER, SHOTS, Event, Quote

EV = Event("x", "1", "Celta de Vigo", "Atlético Madrid",
           datetime(2026, 12, 20, 15, 15, tzinfo=timezone.utc), key="sr:1")


def ladder(group, subject, stat, prices):
    return [Quote(source=group, group=group, event=EV, stat=stat, scope=PLAYER, subject=subject,
                  subject_key=subject, line=k - 0.5, side=OVER, odds=o, label="")
            for k, o in prices.items()]


def test_normal_disagreement_between_books_is_not_an_alert():
    # Marcos Llorente 2+ shots: Paf 4.40, bwin 4.40, Codere 3.00, Winamax 4.00
    qs = (ladder("kambi", "llorente", SHOTS, {1: 1.55, 2: 4.40, 3: 12.0})
          + ladder("bwin", "llorente", SHOTS, {1: 1.57, 2: 4.40, 3: 11.0})
          + ladder("codere", "llorente", SHOTS, {1: 1.40, 2: 3.00, 3: 8.0})
          + ladder("winamax", "llorente", SHOTS, {1: 1.50, 2: 4.00, 3: 10.0}))
    assert detect(qs, Thresholds()) == []


def test_mispricing_confirmed_by_every_other_book_is_an_alert():
    # Oroz 2+ fouls won: Codere 2.00 while Winamax / Kirolbet-like / bwin-like price ~1.32-1.44
    qs = (ladder("codere", "oroz", FOULS_WON, {1: 1.10, 2: 2.00, 3: 5.0})
          + ladder("winamax", "oroz", FOULS_WON, {1: 1.03, 2: 1.32, 3: 1.98, 4: 3.4})
          + ladder("other1", "oroz", FOULS_WON, {1: 1.05, 2: 1.35, 3: 2.25})
          + ladder("other2", "oroz", FOULS_WON, {1: 1.04, 2: 1.44, 3: 2.40}))
    alerts = detect(qs, Thresholds())
    hits = [a for a in alerts if a.quote.group == "codere" and a.quote.line == 1.5]
    assert len(hits) == 1
    assert len(hits[0].refs) == 3 and hits[0].ev > 0.25
    # nobody else gets flagged
    assert all(a.quote.group == "codere" for a in alerts)
