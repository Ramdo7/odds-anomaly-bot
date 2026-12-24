"""Common data model shared by every bookmaker source."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

# Statistic keys used across all sources
SHOTS = "shots"
SHOTS_ON_TARGET = "shots_on_target"
FOULS_COMMITTED = "fouls_committed"
FOULS_WON = "fouls_won"
FOULS_TOTAL = "fouls_total"      # committed + won (bwin's "Jugador - Total de faltas")
TACKLES = "tackles"
CORNERS = "corners"
CARDS = "cards"
SAVES = "saves"

STAT_LABELS_ES = {
    SHOTS: "remates",
    SHOTS_ON_TARGET: "remates a puerta",
    FOULS_COMMITTED: "faltas cometidas",
    FOULS_WON: "faltas recibidas",
    FOULS_TOTAL: "faltas totales (com.+rec.)",
    TACKLES: "entradas",
    CORNERS: "córners",
    CARDS: "tarjetas",
    SAVES: "paradas",
}

PLAYER = "player"
TEAM = "team"
MATCH = "match"

OVER = "over"
UNDER = "under"

# Every bookmaker the bot can read: id -> (name shown in Telegram, price feed).
# Bookmakers sharing a feed (Marca = Versus, 888 = William Hill, Paf = LeoVegas...) price almost the same,
# so they count once as "the other bookmakers".
BOOKS = {
    "codere": ("Codere", "codere"), "paf": ("Paf", "kambi"), "winamax": ("Winamax", "winamax"),
    "bwin": ("bwin", "bwin"),
    # read through Oddschecker
    "bet365": ("bet365", "bet365"), "888": ("888sport", "888"), "williamhill": ("William Hill", "888"),
    "betfair": ("Betfair", "betfair"), "dazn": ("DAZN Bet", "dazn"), "betway": ("Betway", "betway"),
    # LeoVegas, YoSports and MonoPoly run on Kambi, like Paf: the same prices
    "leovegas": ("LeoVegas", "kambi"), "yosports": ("YoSports", "kambi"),
    "monopoly": ("MonoPoly Sports", "kambi"), "versus": ("Versus", "versus"), "marca": ("Marca Apuestas", "versus"),
    "sportium": ("Sportium", "sportium"), "retabet": ("Retabet", "retabet"), "luckia": ("Luckia", "luckia"),
    "tonybet": ("TonyBet", "tonybet"), "1xbet": ("1xBet", "1xbet"), "jokerbet": ("Jokerbet", "jokerbet"),
    "interwetten": ("Interwetten", "interwetten"), "olybet": ("Olybet", "olybet"), "casumo": ("Casumo", "casumo"),
    "paston": ("Paston", "paston"), "casinobarcelona": ("Casino Barcelona", "casinobarcelona"),
    "casinogranmadrid": ("Casino Gran Madrid", "kambi"),
    "oddschecker": ("Oddschecker", "oddschecker"),        # the source, not a bookmaker
}


def book_name(source: str) -> str:
    return BOOKS.get(source, (source, source))[0]


def book_group(source: str) -> str:
    return BOOKS.get(source, (source, source))[1]


@dataclass
class Event:
    """A match as seen by one source."""
    source: str
    source_id: str
    home: str
    away: str
    start: datetime          # timezone-aware, UTC
    sr_id: Optional[int] = None   # Sportradar id when the source exposes it
    league: str = ""
    key: str = ""            # canonical key, filled in by matching.py


@dataclass
class Quote:
    """One price for one outcome, normalised.

    line follows the over/under convention: "2+ fouls" -> line 1.5, side over.
    subject is the player name (scope=player), "home"/"away" (scope=team) or "match".
    """
    source: str
    group: str
    event: Event
    stat: str
    scope: str
    subject: str
    line: float
    side: str
    odds: float
    label: str = ""
    subject_key: str = field(default="")   # canonical player key, filled in by matching.py

    @property
    def threshold(self) -> int:
        """Smallest count that wins the over side (1.5 -> 2)."""
        return int(round(self.line + 0.5))

    def market_key(self) -> tuple:
        return (self.event.key, self.stat, self.scope, self.subject_key or self.subject)

    def selection_key(self) -> tuple:
        return self.market_key() + (self.line, self.side)
