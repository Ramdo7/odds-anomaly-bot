"""A simulated league with known team strengths, in the same shape as History.snapshot()."""
from __future__ import annotations

import math
import random

from oddsbot.history import Snapshot
from oddsbot.models import CARDS, CORNERS, FOULS_COMMITTED, FOULS_WON, SAVES, SHOTS, SHOTS_ON_TARGET

NAMES = {1: "Athletic Club", 2: "Real Betis", 3: "Barcelona", 4: "Real Madrid", 5: "Getafe",
         6: "Levante", 7: "Alavés", 8: "Elche", 9: "Celta Vigo", 10: "Atlético Madrid"}
START_TS = 1_700_000_000          # November 2023: everything is in the past


def _pois(rng: random.Random, lam: float) -> int:
    limit, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p < limit:
            return k
        k += 1


def _nb(rng: random.Random, lam: float, phi: float) -> int:
    """Gamma-Poisson mixture with variance phi * lam."""
    r = lam / (phi - 1)
    return _pois(rng, rng.gammavariate(r, lam / r))


def build(seasons: int = 2, seed: int = 7) -> tuple[Snapshot, dict]:
    rng = random.Random(seed)
    teams = list(NAMES)
    truth = {"att": {t: math.exp(rng.gauss(0, 0.25)) for t in teams},
             "dfn": {t: math.exp(rng.gauss(0, 0.2)) for t in teams},
             "corner_att": {t: math.exp(rng.gauss(0, 0.2)) for t in teams},
             "foul": {t: math.exp(rng.gauss(0, 0.15)) for t in teams}}
    players = {t: [(t * 100 + i, rng.uniform(0.3, 3.5), rng.uniform(0.4, 2.5)) for i in range(11)] for t in teams}
    snap = Snapshot()
    snap.team_names.update(NAMES)
    eid, ts = 0, START_TS
    rounds = [(h, a) for h in teams for a in teams if h != a]     # double round robin = 90 matches
    team_rows, player_rows = [], []
    for _ in range(seasons):
        rng.shuffle(rounds)
        for i in range(0, len(rounds), 5):
            ts += 7 * 86400
            for h, a in rounds[i:i + 5]:
                eid += 1
                snap.matches[eid] = {"ts": ts, "home_id": h, "away_id": a}
                stats = {}
                for team, opp, home in ((h, a, True), (a, h, False)):
                    shots = _pois(rng, (13.5 if home else 11.0) * truth["att"][team] * truth["dfn"][opp])
                    sot = sum(rng.random() < 0.35 for _ in range(shots))
                    stats[team] = {SHOTS: shots, SHOTS_ON_TARGET: sot,
                                   CORNERS: _nb(rng, (5.5 if home else 4.5) * truth["corner_att"][team], 1.6),
                                   CARDS: _pois(rng, 2.3 * truth["foul"][team]),
                                   FOULS_COMMITTED: _pois(rng, 12.5 * truth["foul"][team])}
                for team, opp in ((h, a), (a, h)):
                    stats[team][SAVES] = sum(rng.random() < 0.7 for _ in range(stats[opp][SHOTS_ON_TARGET]))
                    row = {"event_id": eid, "team_id": team, "ts": ts, "is_home": team == h,
                           "opp": opp, **stats[team]}
                    team_rows.append(row)
                    for pid, shot_rate, foul_rate in players[team]:
                        minutes = 90 if rng.random() < 0.8 else rng.choice([20, 65])
                        f = minutes / 90
                        player_rows.append({
                            "event_id": eid, "player_id": pid, "team_id": team, "ts": ts,
                            "name": f"Player {pid}", "minutes": minutes,
                            SHOTS: _pois(rng, shot_rate * f * stats[team][SHOTS] / 12),
                            SHOTS_ON_TARGET: 0,
                            FOULS_WON: _pois(rng, foul_rate * f * stats[opp][FOULS_COMMITTED] / 12.5 * 0.9),
                            FOULS_COMMITTED: _pois(rng, foul_rate * f * 0.8)})
    for row in sorted(team_rows, key=lambda r: -r["ts"]):
        snap.team_series[row["team_id"]].append(row)
        snap.team_match[(row["event_id"], row["team_id"])] = row
    for row in sorted(player_rows, key=lambda r: -r["ts"]):
        snap.player_rows[row["player_id"]].append(row)
        snap.event_players[row["event_id"]].append(row)
        snap.player_names.setdefault(row["player_id"], row["name"])
        snap.team_players[row["team_id"]].add(row["player_id"])
    snap.player_names[101] = "Iñaki Williams"          # a real-looking name for name matching
    return snap, truth
