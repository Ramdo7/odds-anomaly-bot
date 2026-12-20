"""Name normalisation and fuzzy matching for players and teams."""
from __future__ import annotations

import re
import unicodedata

from rapidfuzz import fuzz

_PUNCT = re.compile(r"[^a-z0-9 ]+")
_SPACES = re.compile(r"\s+")
_TEAM_NOISE = {"fc", "cf", "cd", "ud", "sd", "rcd", "ca", "sad", "club", "de", "afc"}


def norm(text: str) -> str:
    """Lowercase, strip accents and punctuation, collapse spaces.

    "López, Unai" (surname first, used by bwin and Kirolbet) becomes "unai lopez".
    """
    text = text or ""
    if text.count(",") == 1:
        last, first = (part.strip() for part in text.split(","))
        text = f"{first} {last}"
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = _PUNCT.sub(" ", text.lower())
    return _SPACES.sub(" ", text).strip()


# Spanish bookmakers write foreign clubs in Spanish ("Bolonia", "Marsella"); ESPN in English.
# Applied to the whole normalised name first, then word by word.
_TEAM_ALIASES = {
    # Italy
    "bolonia": "bologna", "napoles": "napoli", "ssc napoli": "napoli", "ac milan": "milan",
    "inter": "internazionale", "inter de milan": "internazionale", "inter milan": "internazionale",
    "fc internazionale milano": "internazionale", "as roma": "roma", "turin": "torino",
    "genova": "genoa", "hellas verona": "verona",
    # France
    "marsella": "marseille", "olympique de marsella": "marseille", "olympique de marseille": "marseille",
    "olympique lyon": "lyon", "olympique lyonnais": "lyon", "olympique de lyon": "lyon", "niza": "nice",
    "ogc nice": "nice", "estrasburgo": "strasbourg", "rc strasbourg": "strasbourg", "psg": "paris saint germain",
    "paris sg": "paris saint germain", "paris st germain": "paris saint germain", "paris fc": "parisfc",
    "rennes": "stade rennais", "stade rennes": "stade rennais", "burdeos": "bordeaux", "tolosa": "toulouse",
    "le havre": "le havre ac", "auxerre": "aj auxerre",
    # Germany
    "bayern de munich": "bayern munich", "bayern munchen": "bayern munich", "fc bayern munchen": "bayern munich",
    "colonia": "cologne", "fc colonia": "cologne", "koln": "cologne", "1 fc koln": "cologne",
    "fc koln": "cologne", "maguncia": "mainz", "fsv mainz 05": "mainz", "mainz 05": "mainz",
    "1 fsv mainz 05": "mainz", "friburgo": "freiburg", "wolfsburgo": "wolfsburg", "hamburgo": "hamburg sv",
    "hamburger sv": "hamburg sv", "augsburgo": "augsburg", "eintracht francfort": "eintracht frankfurt",
    "francfort": "frankfurt", "schalke": "schalke 04", "fc schalke 04": "schalke 04",
    "monchengladbach": "borussia monchengladbach", "b monchengladbach": "borussia monchengladbach",
    "gladbach": "borussia monchengladbach", "leverkusen": "bayer leverkusen", "dortmund": "borussia dortmund",
    "union berlin": "1 union berlin", "hoffenheim": "tsg hoffenheim", "leipzig": "rb leipzig",
    # England
    "man utd": "manchester united", "man united": "manchester united", "man city": "manchester city",
    "spurs": "tottenham hotspur", "tottenham": "tottenham hotspur", "wolves": "wolverhampton wanderers",
    "wolverhampton": "wolverhampton wanderers", "nottm forest": "nottingham forest",
    "brighton": "brighton hove albion", "bournemouth": "afc bournemouth", "newcastle": "newcastle united",
    "leeds": "leeds united", "west ham": "west ham united",
}


def norm_team(text: str) -> str:
    name = norm(text)
    name = _TEAM_ALIASES.get(name, name)
    words = [t for t in name.split() if t not in _TEAM_NOISE]
    name = " ".join(words)
    return _TEAM_ALIASES.get(name, name)


def team_similarity(a: str, b: str) -> float:
    a, b = norm_team(a), norm_team(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 100.0
    # "r madrid" vs "real madrid": abbreviations score well with partial matching
    return max(fuzz.token_set_ratio(a, b), fuzz.partial_ratio(a, b))


def same_player(a: str, b: str) -> bool:
    """True when two spellings refer to the same player.

    Handles accents ("Raúl" / "Raul"), Jr/Junior and one name being a subset of the
    other ("Endrick" / "Endrick Felipe"), but requires the surname-like token to agree.
    """
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    na = na.replace(" jr", " junior")
    nb = nb.replace(" jr", " junior")
    ta, tb = na.split(), nb.split()
    # "l sucic" / "luka sucic": an initial plus the same surname
    if len(ta) >= 2 and len(tb) >= 2 and ta[-1] == tb[-1]:
        if (len(ta[0]) == 1 and tb[0].startswith(ta[0])) or (len(tb[0]) == 1 and ta[0].startswith(tb[0])):
            return True
    if set(ta) <= set(tb) or set(tb) <= set(ta):
        return ta[-1] in tb or tb[-1] in ta
    score = fuzz.token_sort_ratio(na, nb)
    if score >= 90:
        return True
    return score >= 82 and (ta[-1] == tb[-1] or fuzz.ratio(ta[-1], tb[-1]) >= 85)


def pick_team(name: str, home: str, away: str, min_score: float = 60.0) -> str | None:
    """Map a team name written by a source to 'home' or 'away'."""
    sh, sa = team_similarity(name, home), team_similarity(name, away)
    best = max(sh, sa)
    if best < min_score or abs(sh - sa) < 5:
        return None
    return "home" if sh > sa else "away"
