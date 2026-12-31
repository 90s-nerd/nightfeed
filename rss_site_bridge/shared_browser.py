"""One full browser for site checks and Safe Browser.

Many sites turn away a browser that runs without a window, even for pages anyone can open. This runs the full Chromium in a
window, on a virtual screen where the server has none, and keeps one profile so sites see a returning visitor. Nothing about
the browser is disguised.

A profile can be open in only one browser at a time, so every user attaches to the same one from its own thread. It starts
when it is first needed and closes after a quiet spell to give its memory back.
"""
from __future__ import annotations

import atexit
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import mkdtemp
from threading import Event, Lock, Thread
import time
from typing import Any, Callable, Iterator

IDLE_SECONDS = 120
START_SECONDS = 25
SCREEN = "1440x900x24"
# A container that was stopped leaves these behind, and Chromium then takes the profile for one in use elsewhere.
STALE_LOCKS = ("SingletonLock", "SingletonCookie", "SingletonSocket", "DevToolsActivePort")


@contextmanager
def screen() -> Iterator[dict[str, str] | None]:
    """Yield the environment for a browser with a window, or None when this machine can't show one."""
    choice = os.environ.get("NIGHTFEED_BROWSER_WINDOW", "auto").strip().lower()
    if choice in {"0", "false", "no", "off"}:
        yield None
    elif os.environ.get("DISPLAY") or choice in {"1", "true", "yes", "on"}:
        yield dict(os.environ)
    elif sys.platform != "linux" or not shutil.which("Xvfb"):
        yield None
    else:
        read, write = os.pipe()
        process = subprocess.Popen(["Xvfb", "-displayfd", str(write), "-screen", "0", SCREEN, "-nolisten", "tcp"], pass_fds=(write,),
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(write)
        try:
            with os.fdopen(read) as ready:
                number = ready.readline().strip()  # Empty when Xvfb gave up.
            yield dict(os.environ, DISPLAY=f":{number}") if number else None
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


def prefer_downloads(folder: Path) -> None:
    """Save PDF files like any download. The browser's own viewer would keep them out of the Downloads tray."""
    path = folder / "Default" / "Preferences"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
        settings.setdefault("plugins", {})["always_open_pdf_externally"] = True
    except (OSError, ValueError, AttributeError, TypeError):
        settings = {"plugins": {"always_open_pdf_externally": True}}
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps(settings), encoding="utf-8")


class SharedBrowser:
    def __init__(self) -> None:
        self.profile: Path | None = None
        self.timezone: Callable[[], str] = lambda: ""
        self.windowed = False
        self._lock = Lock()
        self._users = 0
        self._last_used = 0.0
        self._address = ""
        self._error = ""
        self._stop = Event()
        self._thread: Thread | None = None

    @contextmanager
    def attach(self, playwright: Any) -> Iterator[Any]:
        """Connect the caller's Playwright to the browser, starting it if needed. ``contexts[0]`` is the lasting profile."""
        with self._lock:
            if self._thread is None or not self._thread.is_alive() or self._stop.is_set():
                self._start()
            self._users += 1
            address = self._address
        try:
            browser = playwright.chromium.connect_over_cdp(address)
            try:
                yield browser
            finally:
                browser.close()  # Only disconnects; the browser stays open for the others.
        finally:
            with self._lock:
                self._users -= 1
                self._last_used = time.monotonic()

    def close(self) -> None:
        with self._lock:
            self._finish()

    def _finish(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def _start(self) -> None:
        self._finish()
        self._stop, self._address, self._error = Event(), "", ""
        self._last_used = time.monotonic()
        ready = Event()
        self._thread = Thread(target=self._run, args=(self._stop, ready), daemon=True, name="shared-browser")
        self._thread.start()
        if not ready.wait(timeout=START_SECONDS):
            self._stop.set()
            raise RuntimeError("Browser mode failed: the browser did not start in time.")
        if self._error:
            raise RuntimeError(f"Browser mode failed: {self._error}")

    def _run(self, stop: Event, ready: Event) -> None:
        temporary = None
        try:
            from playwright.sync_api import sync_playwright

            if self.profile is None:
                temporary = Path(mkdtemp(prefix="nightfeed-browser-"))
            folder = temporary or self.profile
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            for name in STALE_LOCKS:
                (folder / name).unlink(missing_ok=True)
            prefer_downloads(folder)
            with screen() as env, sync_playwright() as playwright:
                self.windowed = env is not None
                env = env or dict(os.environ)
                if self.timezone():
                    env["TZ"] = self.timezone()
                context = playwright.chromium.launch_persistent_context(
                    folder,
                    headless=not self.windowed,
                    **({"channel": "chromium"} if self.windowed else {}),
                    env=env,
                    no_viewport=True,
                    service_workers="block",
                    args=["--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1", "--disk-cache-size=52428800"],
                )
                try:
                    port = (folder / "DevToolsActivePort").read_text().split()[0]
                    self._address = f"http://127.0.0.1:{port}"
                    ready.set()
                    page = context.pages[0]
                    while not stop.is_set():
                        page.wait_for_timeout(250)  # Raises once the browser is gone, so the next user starts a new one.
                        # Taken without waiting: whoever holds the lock is about to use the browser or to close it.
                        if self._lock.acquire(blocking=False):
                            try:
                                if not self._users and time.monotonic() - self._last_used > IDLE_SECONDS:
                                    stop.set()
                            finally:
                                self._lock.release()
                finally:
                    context.close()
        except BaseException as exc:
            self._error = str(exc)
        finally:
            stop.set()
            ready.set()
            if temporary is not None:
                shutil.rmtree(temporary, ignore_errors=True)


shared_browser = SharedBrowser()
atexit.register(shared_browser.close)
