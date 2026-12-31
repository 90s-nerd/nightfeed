"""Decide which pages Safe Browser may open by itself.

Ad scripts turn a tap anywhere into a new window or send the page itself to another site. No list of ad addresses keeps up
with them, so this goes by what the person did: a page may move within its own site, to a site they chose, or where a form
or something they typed takes it. Anything else stays closed and is offered to them instead.
"""
from __future__ import annotations

import time
from urllib.parse import urlparse

# How long after a tap or a key a page may still act on it.
RECENT_SECONDS = 8
MAX_OFFERS = 3
SHARED_ENDINGS = {"ac", "co", "com", "edu", "gob", "gov", "gouv", "govt", "mil", "ne", "net", "or", "org"}


def site(url: str) -> str:
    """The part of an address one owner holds: news.example.co.uk and example.co.uk are the same site."""
    host = (urlparse(url).hostname or "").rstrip(".").lower()
    labels = host.split(".")
    if labels[-1].isdigit() or ":" in host:
        return host
    shared = len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in SHARED_ENDINGS
    return ".".join(labels[-3 if shared else -2:])


class PageGuard:
    def __init__(self) -> None:
        self.chosen: set[str] = set()
        self.offers: list[str] = []
        self._requested = False
        self._link = ""
        self._acted = self._typed = float("-inf")

    def request(self, url: str = "") -> None:
        """The person asked for a page: an address, Back, Forward or Reload. The next navigation is theirs."""
        self._requested = True
        self.offers = []
        if url:
            self.chosen.add(site(url))

    def request_done(self) -> None:
        self._requested = False

    def tapped(self, link: str = "") -> None:
        """The person tapped, on a link they could see if there was one."""
        self._acted, self._link, self.offers = time.monotonic(), link, []

    def typed(self) -> None:
        self._acted = self._typed = time.monotonic()
        self._link = ""

    def allows(self, url: str, current: str, *, form: bool = False) -> bool:
        """Whether the page may go to ``url``."""
        if self._requested:
            self._requested = False
            return True
        now, target = time.monotonic(), site(url)
        if not target or target == site(current) or target in self.chosen or not site(current):
            return True
        acted = now - self._acted < RECENT_SECONDS
        if acted and self._link and site(self._link) == target:
            self.chosen.add(target)
            return True
        # Signing in and paying send forms between sites, and Enter may search or submit by script.
        return (form and acted) or now - self._typed < RECENT_SECONDS

    def offer(self, url: str) -> None:
        """Keep a stopped page for the person to open, one for each site, newest first."""
        if urlparse(url).scheme in {"http", "https"}:
            self.offers = [url, *(other for other in self.offers if site(other) != site(url))][:MAX_OFFERS]
