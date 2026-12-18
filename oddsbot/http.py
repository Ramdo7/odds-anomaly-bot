"""Shared HTTP client.

Several bookmakers (Winamax, Betfair, Luckia, Codere…) reject plain HTTP clients by
their TLS/HTTP2 fingerprint, whatever the IP. curl_cffi impersonates a real Chrome
handshake, which is accepted. Do not override the User-Agent: it must match the
impersonated browser.
"""
from __future__ import annotations

from curl_cffi.requests import AsyncSession

IMPERSONATE = "chrome"
HEADERS = {"Accept-Language": "es-ES,es;q=0.9"}


def make_client(timeout: float = 25.0) -> AsyncSession:
    return AsyncSession(impersonate=IMPERSONATE, headers=HEADERS, timeout=timeout,
                        allow_redirects=True, max_clients=8)
