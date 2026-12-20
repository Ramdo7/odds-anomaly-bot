"""Link the same match and the same player across bookmakers."""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta

from .models import PLAYER, Event, Quote
from .names import norm, same_player, team_similarity

MAX_KICKOFF_DIFF = timedelta(minutes=20)
MIN_TEAM_SCORE = 70.0


def assign_event_keys(events: list[Event]) -> None:
    """Give every event a canonical key.

    Codere, Winamax and bwin expose the Sportradar id, which is used directly.
    Others (Paf) are matched by kick-off time and team names.
    """
    anchors: list[Event] = []
    for e in events:
        if e.sr_id:
            e.key = f"sr:{e.sr_id}"
            anchors.append(e)
    for e in events:
        if e.key:
            continue
        best, best_score = None, 0.0
        for a in anchors:
            if abs(a.start - e.start) > MAX_KICKOFF_DIFF:
                continue
            if a.league and e.league and a.league != e.league:
                continue          # same kick-off time in another league
            score = (team_similarity(e.home, a.home) + team_similarity(e.away, a.away)) / 2
            if score > best_score:
                best, best_score = a, score
        if best and best_score >= MIN_TEAM_SCORE:
            e.key = best.key
        else:
            e.key = f"{e.source}:{e.source_id}"
            anchors.append(e)


def assign_player_keys(quotes: list[Quote]) -> None:
    """Cluster player spellings within each match and give each cluster one key."""
    by_event: dict[str, list[Quote]] = defaultdict(list)
    for q in quotes:
        if q.scope == PLAYER:
            by_event[q.event.key].append(q)
        else:
            q.subject_key = q.subject
    for qs in by_event.values():
        clusters: list[list[str]] = []      # each cluster: list of raw names
        key_of: dict[str, str] = {}
        for name in sorted({q.subject for q in qs}, key=lambda n: -len(n)):
            for cl in clusters:
                if same_player(name, cl[0]):
                    cl.append(name)
                    key_of[name] = norm(cl[0])
                    break
            else:
                clusters.append([name])
                key_of[name] = norm(name)
        for q in qs:
            q.subject_key = key_of[q.subject]
