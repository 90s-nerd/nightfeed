"""Known ad servers, from EasyList, the public list most ad blockers use.

The list is fetched from its own project and kept next to the database, because ad servers change their names all the time.
Only the names of whole servers are used, and only for what a page loads from elsewhere: an address the person opens is theirs.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock, Thread
import re
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen

SOURCE = "https://raw.githubusercontent.com/easylist/easylist/master/easylist/easylist_adservers.txt"
FRESH_SECONDS = 7 * 24 * 3600
RETRY_SECONDS = 3600
MAX_BYTES = 8 * 1024 * 1024
MIN_HOSTS = 1000  # Fewer means this is an error page or half a list.
RULE = re.compile(r"\|\|([a-z0-9.-]+\.[a-z0-9-]+)\^(?:\$(?:third-party|document|document,popup))?")
logger = logging.getLogger("nightfeed")


def read_hosts(text: str) -> frozenset[str]:
    return frozenset(match[1] for match in map(RULE.fullmatch, text.splitlines()) if match)


class AdHosts:
    def __init__(self) -> None:
        self.path: Path | None = None
        self._hosts: frozenset[str] = frozenset()
        self._lock = Lock()
        self._tried = float("-inf")

    def use(self, path: Path) -> None:
        """Keep the list at ``path`` and bring it up to date in the background."""
        self.path = path
        try:
            self._hosts = read_hosts(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            self._hosts = frozenset()
        self.refresh()

    def refresh(self) -> None:
        """Fetch a new list if this one is old, without keeping anyone waiting."""
        with self._lock:
            if self.path is None or os.environ.get("NIGHTFEED_AD_LIST", "1").strip().lower() in {"0", "false", "no", "off"}:
                return
            try:
                fresh = bool(self._hosts) and time.time() - self.path.stat().st_mtime < FRESH_SECONDS
            except OSError:
                fresh = False
            if fresh or time.monotonic() - self._tried < RETRY_SECONDS:
                return
            self._tried = time.monotonic()
        Thread(target=self._fetch, args=(self.path,), daemon=True, name="ad-list").start()

    def _fetch(self, path: Path) -> None:
        try:
            with urlopen(Request(SOURCE, headers={"User-Agent": "Nightfeed"}), timeout=30) as response:
                data = response.read(MAX_BYTES + 1)
            hosts = read_hosts(data.decode("utf-8"))
            if len(data) > MAX_BYTES or len(hosts) < MIN_HOSTS:
                raise ValueError("That is not the ad list.")
            with NamedTemporaryFile(dir=path.parent, prefix=path.name, delete=False) as file:
                file.write(data)
            os.replace(file.name, path)
            self._hosts = hosts
        except (OSError, ValueError) as error:
            # The last list keeps working, and pop-ups and ad layers are stopped without it.
            logger.warning("The ad list could not be updated: %s", error)

    def lists(self, url: str) -> bool:
        """Whether this address belongs to a known ad server, or a part of one."""
        labels = (urlparse(url).hostname or "").rstrip(".").lower().split(".")
        return any(".".join(labels[start:]) in self._hosts for start in range(len(labels) - 1))


ad_hosts = AdHosts()
