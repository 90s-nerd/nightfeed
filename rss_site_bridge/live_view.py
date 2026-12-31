"""Send Safe Browser's picture to the person watching, as it changes.

Chromium hands over a new picture whenever the page changes. Only the newest one is kept, so a slow connection skips
pictures instead of falling behind. The watching page confirms what it has shown, and that sets how many may be on their way.

This is one long HTTP response rather than a WebSocket: it passes through a reverse proxy without extra settings there.
"""
from __future__ import annotations

from collections import deque
import struct
from threading import Condition
import time
from typing import Iterator

FRAME_SECONDS = 1 / 30
HEARTBEAT_SECONDS = 2  # Also how a closed page is noticed while nothing changes.
SLOW_SECONDS = 0.3
LOST_SECONDS = 5
MAX_ON_THE_WAY = 8
HEADER = struct.Struct(">II")  # Picture number and size. Size 0 is a heartbeat.


class LiveView:
    def __init__(self) -> None:
        self._changed = Condition()
        self._viewer: object | None = None
        self._closed = False
        self._picture = b""
        self._number = 0
        self._sent: deque[tuple[int, float]] = deque()
        self._allowed = 3

    @property
    def viewer(self) -> object | None:
        """Whoever is watching now. A new view gets a new value."""
        return self._viewer

    def show(self, picture: bytes) -> None:
        with self._changed:
            self._picture = picture
            self._number += 1
            self._changed.notify_all()

    def shown(self, number: int) -> None:
        """The page has drawn this picture. Later answers mean a slower connection, so fewer pictures at once."""
        with self._changed:
            sent_at = None
            while self._sent and self._sent[0][0] <= number:
                sent_at = self._sent.popleft()[1]
            if sent_at is not None:
                slow = time.monotonic() - sent_at > SLOW_SECONDS
                self._allowed = max(1, self._allowed // 2) if slow else min(MAX_ON_THE_WAY, self._allowed + 1)
                self._changed.notify_all()

    def stop(self) -> None:
        """End the current view. The page can ask for a new one."""
        with self._changed:
            self._viewer = None
            self._changed.notify_all()

    def close(self) -> None:
        with self._changed:
            self._closed = True
        self.stop()

    def watch(self) -> Iterator[bytes]:
        """Yield pictures until the page leaves, the session ends or another page takes over."""
        viewer = object()
        with self._changed:
            if self._closed:
                return
            self._viewer = viewer
            self._sent.clear()
            self._allowed = 3
            # An older picture may be long out of date. The browser sends a fresh one when watching starts.
            last = self._number
            self._changed.notify_all()
        try:
            yield HEADER.pack(0, 0)  # Sends the headers right away.
            sent_at = 0.0
            while True:
                with self._changed:
                    quiet_until = time.monotonic() + HEARTBEAT_SECONDS
                    while self._viewer is viewer:
                        now = time.monotonic()
                        if self._sent and now - self._sent[0][1] > LOST_SECONDS:
                            self._sent.clear()  # The answer got lost; don't wait for it forever.
                        due = sent_at + FRAME_SECONDS
                        fresh = self._number != last and len(self._sent) < self._allowed
                        if (fresh and now >= due) or now >= quiet_until:
                            break
                        self._changed.wait((due if fresh else quiet_until) - now)
                    if self._viewer is not viewer:
                        return
                    if fresh:
                        last, sent_at = self._number, time.monotonic()
                        self._sent.append((last, sent_at))
                        chunk = HEADER.pack(last, len(self._picture)) + self._picture
                    else:
                        chunk = HEADER.pack(0, 0)
                yield chunk
        finally:
            with self._changed:
                if self._viewer is viewer:
                    self._viewer = None
