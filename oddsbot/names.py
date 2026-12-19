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


def norm_team(text: str) -> str:
    return " ".join(t for t in norm(text).split() if t not in _TEAM_NOISE)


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
