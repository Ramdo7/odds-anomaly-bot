"""Interface every bookmaker source implements."""
from __future__ import annotations

import asyncio
import logging
import re
from abc import ABC, abstractmethod
from typing import Optional

from curl_cffi.requests import AsyncSession

from ..models import OVER, UNDER, Event, Quote

log = logging.getLogger(__name__)

_NUM = r"(\d+(?:[.,]\d+)?)"
_OVER_UNDER = re.compile(rf"^(m[aá]s|menos)(?: de)?\s+{_NUM}", re.IGNORECASE)
_PLUS = re.compile(r"^(\d+)\s*\+")


def parse_over_under(label: str) -> Optional[tuple[str, float]]:
    """'Más de 9,5' -> ('over', 9.5); 'Menos 29.5' -> ('under', 29.5)."""
    m = _OVER_UNDER.match(label.strip())
    if not m:
        return None
    side = UNDER if m.group(1).lower() == "menos" else OVER
    return side, float(m.group(2).replace(",", "."))


def parse_plus(label: str) -> Optional[float]:
    """'12+' or '19+ tiros' -> line 11.5 / 18.5."""
    m = _PLUS.match(label.strip())
    return int(m.group(1)) - 0.5 if m else None


class Source(ABC):
    name: str = ""
    group: str = ""          # bookmakers sharing one odds feed share a group
    concurrency: int = 4

    def __init__(self, client: AsyncSession, settings: dict):
        self.client = client
        self.settings = settings
        self._sem = asyncio.Semaphore(self.concurrency)

    @abstractmethod
    async def list_events(self, league: dict) -> list[Event]:
        ...

    @abstractmethod
    async def event_quotes(self, event: Event) -> list[Quote]:
        ...

    async def get_json(self, url: str, **kw):
        async with self._sem:
            r = await self.client.get(url, **kw)
            r.raise_for_status()
            return r.json()

    async def get_text(self, url: str, **kw) -> str:
        async with self._sem:
            r = await self.client.get(url, **kw)
            r.raise_for_status()
            return r.text

    def quote(self, event: Event, stat: str, scope: str, subject: str, line: float,
              side: str, odds: float, label: str) -> Quote:
        return Quote(source=self.name, group=self.group, event=event, stat=stat,
                     scope=scope, subject=subject, line=line, side=side,
                     odds=float(odds), label=label)
