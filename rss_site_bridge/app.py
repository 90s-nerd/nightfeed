from __future__ import annotations

from markupsafe import Markup

from . import grouping
from .ad_hosts import ad_hosts
from .live_view import LiveView
from .page_guard import PageGuard, site
from .shared_browser import shared_browser
from .site_feed import FEED_TYPES, advertised_feeds, feed_list, feed_to_html, first_feed, matching, usual_feeds
from .downloaders import register as register_downloaders, eligible_profiles, MAX_SUBMISSION_BYTES, encryption_key
from .downloader_adapters import parse_magnet
from .push_notifications import register as register_push, initialize as initialize_push, enqueue as enqueue_push
from itsdangerous import URLSafeTimedSerializer, BadSignature
from croniter import croniter
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone, tzinfo
from email.message import EmailMessage
from email.utils import format_datetime
from email.utils import formataddr, parseaddr
from fnmatch import fnmatchcase
from html import escape
from pathlib import Path
from importlib.metadata import PackageNotFoundError, version as package_version
from queue import Empty, Queue
from threading import Event, Lock, Thread
from typing import Any, Callable, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, build_opener
import base64
import hashlib
import ipaddress
import json
import logging
import os
import secrets
import re
import smtplib
import sqlite3
import ssl
import sys
import time
import traceback
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET
from xml.dom import minidom
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from flask import Flask, Response, g, has_request_context, jsonify, redirect, render_template, request, send_file, stream_with_context, url_for
except ModuleNotFoundError:
    Flask = Any  # type: ignore[assignment]
    Response = Any  # type: ignore[assignment]
    g = None
    has_request_context = None
    jsonify = None
    redirect = None
    render_template = None
    request = None
    send_file = None
    stream_with_context = None
    url_for = None

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
DEFAULT_USER_AGENT = "rss-site-bridge/0.2 (+https://localhost)"
SCHEDULER_INTERVAL_SECONDS = 30
REQUEST_ID_HEADER = "X-Request-ID"
FAILURE_NOTIFICATION_CATEGORIES = (
    "fetch",
    "http_status",
    "selector",
    "extraction",
    "filter_empty",
    "link_blocked",
    "browser",
    "smtp",
    "app",
)
FAILURE_NOTIFICATION_LABELS = {
    "fetch": "Website/fetch problems",
    "http_status": "HTTP status problems",
    "selector": "Selector match problems",
    "extraction": "Selector or extraction problems",
    "filter_empty": "Filter-empty results",
    "link_blocked": "Blocked/off-site links",
    "browser": "Browser mode problems",
    "smtp": "SMTP delivery problems",
    "app": "Unexpected app errors",
}
FAILURE_NOTIFICATION_SAMPLES = {
    "fetch": "Example: connection refused, timeout, non-HTML response, or page too large.",
    "http_status": "Example: upstream returns 403 Forbidden, 404 Not Found, or 500 Server Error.",
    "selector": "Example: no page elements matched the item selector.",
    "extraction": "Example: matched elements did not contain usable titles or href links.",
    "filter_empty": "Example: extraction worked, but include/exclude filters removed every item.",
    "link_blocked": "Example: a topic URL points off-site or resolves to an unsupported scheme.",
    "browser": "Example: browser mode cannot launch Chromium or cannot receive a document response.",
    "smtp": "Example: email delivery fails because SMTP authentication or transport fails.",
    "app": "Example: an unexpected Nightfeed error that does not fit another category.",
}
_scheduler_lock = Lock()
_scheduler_started = False
_logging_lock = Lock()
_logging_configured = False
SAFE_BROWSER_VIEWPORT = {"width": 1280, "height": 800}
SAFE_BROWSER_MOBILE_VIEWPORT = {"width": 390, "height": 844}
SAFE_BROWSER_SESSION_TTL_SECONDS = 10 * 60
# Each live view keeps one web server thread. The Dockerfile starts 12, so the rest of the app always has some left.
SAFE_BROWSER_MAX_LIVE_VIEWS = 4
SAFE_BROWSER_BLOCKED_HOST_PARTS = (
    "doubleclick.",
    "googlesyndication.",
    "googleadservices.",
    "trafficjunky.",
    "exoclick.",
    "popads.",
    "popcash.",
    "propellerads.",
    "adsterra.",
    "onclicka.",
    "adsco.re",
    "displayvertising.",
)


def is_ad_address(url: str) -> bool:
    hostname = (urlparse(url).hostname or "").lower()
    return any(part in hostname for part in SAFE_BROWSER_BLOCKED_HOST_PARTS) or ad_hosts.lists(url)


_safe_browser_sessions: dict[str, "SafeBrowserSession"] = {}
_safe_browser_sessions_lock = Lock()


@dataclass
class FeedRequest:
    feed_title: str
    source_url: str
    item_selector: str
    title_selector: str
    link_selector: str
    summary_selector: str
    max_items: int
    refresh_interval_minutes: int
    fetch_mode: str
    notify_on_success: bool = False
    notify_on_failure: bool = True
    notify_failure_categories: tuple[str, ...] = FAILURE_NOTIFICATION_CATEGORIES
    filter_rules: str = ""
    exclude_filter_rules: str = ""
    cron_expression: str = ""
    schedule_timezone: str = "UTC"
    priority: int = 0
    # A second address the owner has approved for this feed's links. Never taken from submitted values.
    allowed_link_host: str = ""

    def __post_init__(self) -> None:
        selected = tuple(
            category
            for category in self.notify_failure_categories
            if category in FAILURE_NOTIFICATION_CATEGORIES
        )
        if not self.notify_on_failure:
            selected = ()
        self.notify_failure_categories = selected
        self.notify_on_failure = bool(selected)


@dataclass
class FeedEntry:
    title: str
    link: str
    summary: str
    published_at: datetime
    id: int | None = None
    seen_at: str | None = None
    saved_at: str | None = None
    updated_at: str | None = None
    update_seen_at: str | None = None
    changes_json: str = "[]"

    @property
    def is_updated(self) -> bool:
        return bool(self.seen_at and self.updated_at and self.updated_at > max(self.seen_at, self.update_seen_at or ""))

    @property
    def topic_changes(self) -> list:
        return json.loads(self.changes_json)


@dataclass
class FetchedDocument:
    html: str
    final_url: str
    is_feed: bool = False  # The html was made from the site's RSS or Atom feed.


@dataclass
class StoredProfile:
    id: int
    feed_token: str
    feed_title: str
    source_url: str
    item_selector: str
    title_selector: str
    link_selector: str
    summary_selector: str
    filter_rules: str
    exclude_filter_rules: str
    max_items: int
    refresh_interval_minutes: int
    fetch_mode: str
    notify_on_success: bool
    notify_on_failure: bool
    notify_failure_categories: tuple[str, ...]
    active: bool
    last_status: str
    last_error: str
    last_refreshed_at: str
    refresh_anchor_at: str
    created_at: str
    updated_at: str
    item_count: int = 0
    cron_expression: str = ""
    schedule_timezone: str = "UTC"
    priority: int = 0
    allowed_link_host: str = ""
    blocked_link_host: str = ""

    def to_feed_request(self) -> FeedRequest:
        return FeedRequest(
            feed_title=self.feed_title,
            source_url=self.source_url,
            item_selector=self.item_selector,
            title_selector=self.title_selector,
            link_selector=self.link_selector,
            summary_selector=self.summary_selector,
            filter_rules=self.filter_rules,
            exclude_filter_rules=self.exclude_filter_rules,
            max_items=self.max_items,
            refresh_interval_minutes=self.refresh_interval_minutes,
            cron_expression=self.cron_expression,
            schedule_timezone=self.schedule_timezone,
            priority=self.priority,
            fetch_mode=self.fetch_mode,
            notify_on_success=self.notify_on_success,
            notify_on_failure=self.notify_on_failure,
            notify_failure_categories=self.notify_failure_categories,
            allowed_link_host=self.allowed_link_host,
        )


@dataclass
class AppSettings:
    timezone_name: str = "UTC"
    public_base_url: str = ""
    smtp_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 0
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    smtp_to_email: str = ""
    smtp_from_email: str = ""


@dataclass
class Notification:
    id: int
    profile_id: int | None
    profile_title: str
    event_type: str
    severity: str
    category: str
    title: str
    message: str
    source_url: str
    created_at: str
    read_at: str
    emailed_at: str
    metadata_json: str


class SafeBrowserSession:
    def __init__(self, source_url: str, profile_id: int | None, item_id: int | None):
        self.id = secrets.token_urlsafe(24)
        self.source_url = source_url
        self.profile_id = profile_id
        self.item_id = item_id
        self.created_at = time.monotonic()
        self.last_activity = self.created_at
        self.commands: Queue[tuple[str, dict[str, Any], Queue[Any]]] = Queue()
        self.ready = Event()
        self.error = ""
        self.closed = False
        self.live = LiveView()
        self.thread = Thread(target=self._run, daemon=True, name=f"safe-browser-{self.id[:8]}")

    def start(self) -> None:
        self.thread.start()
        if not self.ready.wait(timeout=25):
            self.closed = True
            raise RuntimeError("The safe browser did not start in time.")
        if self.error:
            raise RuntimeError(self.error)

    def execute(self, action: str, **payload: Any) -> Any:
        if self.closed:
            raise RuntimeError(self.error or "This safe browser session has ended.")
        response: Queue[Any] = Queue(maxsize=1)
        self.last_activity = time.monotonic()
        self.commands.put((action, payload, response))
        try:
            result = response.get(timeout=25)
        except Empty as exc:
            raise RuntimeError("The safe browser did not respond in time.") from exc
        if isinstance(result, BaseException):
            raise RuntimeError(str(result)) from result
        return result

    def stop(self) -> None:
        if self.closed:
            return
        response: Queue[Any] = Queue(maxsize=1)
        self.commands.put(("stop", {}, response))
        try:
            response.get(timeout=5)
        except Empty:
            pass

    def _run(self) -> None:
        try:
            from playwright.sync_api import Error as PlaywrightError
            from playwright.sync_api import sync_playwright
        except ModuleNotFoundError:
            self.error = "Safe browsing requires Playwright and Chromium. Install the optional browser dependency first."
            self.closed = True
            self.ready.set()
            return

        popup_attempts = 0
        blocked_requests = 0
        last_user_interaction = 0.0
        viewport_mode = "desktop"
        guard = PageGuard()
        downloads: dict[str, dict[str, Any]] = {}
        magnet_error = ""

        try:
            with TemporaryDirectory(prefix="nightfeed-safe-") as download_dir, sync_playwright() as playwright, shared_browser.attach(playwright) as browser:
                # Each session has its own downloads and windows, but brings and leaves the lasting profile's cookies, so
                # a check that was answered or a choice that was made here also counts for the automatic checks.
                lasting = browser.contexts[0]
                context = browser.new_context(
                    accept_downloads=True,
                    java_script_enabled=True,
                    service_workers="block",
                    viewport=SAFE_BROWSER_VIEWPORT,
                )
                kept_cookies = lasting.cookies()
                context.add_cookies(kept_cookies)
                cookies_checked = time.monotonic()

                def keep_cookies():
                    nonlocal kept_cookies, cookies_checked
                    cookies_checked = time.monotonic()
                    cookies = context.cookies()
                    changed = [cookie for cookie in cookies if cookie not in kept_cookies]
                    if changed:
                        lasting.add_cookies(changed)
                    kept_cookies = cookies

                def capture_magnet(source, uri):
                    nonlocal magnet_error
                    # Capturing only offers a review action; it never contacts a downloader.
                    if time.monotonic() - last_user_interaction > 8:
                        return
                    try:
                        magnet = parse_magnet(uri)
                        if any(item.get("fingerprint") == magnet["fingerprint"] for item in downloads.values()):
                            return
                        if sum(item.get("kind") == "magnet" for item in downloads.values()) >= 100:
                            raise ValueError("This session has too many magnet links. Start a new session.")
                        identity = secrets.token_urlsafe(16)
                        downloads[identity] = {
                            "id": identity, "name": magnet["name"], "kind": "magnet",
                            "uri": magnet["uri"], "fingerprint": magnet["fingerprint"],
                            "size": 0, "total": 0, "status": "ready",
                        }
                        magnet_error = ""
                    except ValueError as exc:
                        magnet_error = str(exc)

                context.expose_binding("__nightfeedCaptureMagnet", capture_magnet)
                context.add_init_script(
                    """
                    (() => {
                      // A browser with a window asks which program should open a link like magnet: or mailto:, or how to
                      // print, and takes no input until someone answers. Nobody can see that question here.
                      window.navigation?.addEventListener('navigate', (event) => {
                        const target = event.destination.url;
                        if (/^(https?|about|blob|data|javascript|file):/i.test(target) || !event.cancelable) return;
                        event.preventDefault();
                        if (/^magnet:/i.test(target)) window.__nightfeedCaptureMagnet(target).catch(() => {});
                      });
                      // Stopping a move to another site from outside also stops a page that is still loading, so ask first.
                      let agreed = '';
                      if (window === window.top) window.navigation?.addEventListener('navigate', (event) => {
                        const target = event.destination.url;
                        if (document.readyState === 'complete' || event.navigationType === 'traverse' || !event.cancelable
                            || event.formData || !/^https?:/i.test(target) || target === agreed || new URL(target).host === location.host) return;
                        event.preventDefault();
                        window.__nightfeedMayLeave(target).then((allowed) => {
                          if (allowed) { agreed = target; location.replace(target); }
                        }, () => {});
                      });
                      window.print = () => {};
                      // Ad scripts add frames of their own making on top of the page: see-through ones over all of it, so that every
                      // tap is theirs, or a box outside the page's body. Consent notices, chat buttons and human checks come from an
                      // address or are part of the body, and stay.
                      const clearCovers = () => {
                        for (const frame of document.querySelectorAll('iframe')) {
                          if (/^https?:/i.test(frame.src)) continue;
                          let cover = null;
                          for (let el = frame; el && el !== document.body && el !== document.documentElement; el = el.parentElement) {
                            const box = el.getBoundingClientRect(), {position} = getComputedStyle(el);
                            if (position === 'fixed' && box.width >= innerWidth * .8 && box.height >= innerHeight * .8) cover = el;
                            if (el.parentElement === document.documentElement && (position === 'fixed' || position === 'absolute')) cover = el;
                          }
                          cover?.remove();
                        }
                      };
                      if (window === window.top) {
                        let clearing = 0;
                        new MutationObserver(() => {
                          clearing ||= setTimeout(() => { clearing = 0; clearCovers(); }, 100);
                        }).observe(document, {childList: true, subtree: true, attributes: true, attributeFilter: ['style', 'class', 'srcdoc']});
                      }
                      const originalOpen = window.open;
                      window.open = function(url, ...args) {
                        if (/^magnet:/i.test(String(url))) {
                          window.__nightfeedCaptureMagnet(String(url)).catch(() => {});
                          return null;
                        }
                        return originalOpen.call(this, url, ...args);
                      };
                      window.addEventListener('click', (event) => {
                        const link = event.composedPath().find(node => node.matches?.('a[href]'));
                        if (link && /^magnet:/i.test(link.href)) {
                          event.preventDefault();
                          event.stopImmediatePropagation();
                          if (event.isTrusted) window.__nightfeedCaptureMagnet(link.href).catch(() => {});
                          return;
                        }
                        const anchor = event.target && event.target.closest ? event.target.closest('a[target="_blank"]') : null;
                        if (anchor && anchor.href) {
                          event.preventDefault();
                          window.location.assign(anchor.href);
                        }
                      }, true);
                    })();
                    """
                )

                def may_leave(source, url):
                    allowed = guard.allows(url, page.url)
                    if not allowed:
                        offer_page(url)
                    return allowed

                context.expose_binding("__nightfeedMayLeave", may_leave)
                page = context.new_page()
                document_id = 0

                def document_navigated(frame):
                    nonlocal document_id
                    if frame == page.main_frame:
                        document_id += 1

                page.on("framenavigated", document_navigated)
                navigation_events = context.new_cdp_session(page)
                navigation_events.send("Page.enable")
                own_frames = {navigation_events.send("Page.getFrameTree")["frameTree"]["frame"]["id"]}
                navigation_events.on("Page.frameAttached", lambda event: own_frames.add(event["frameId"]))
                form_target = ""

                def navigation_requested(event):
                    nonlocal form_target
                    if event["url"].lower().startswith("magnet:"):
                        capture_magnet(None, event["url"])
                    form_target = event["url"] if event["reason"].startswith("formSubmission") else ""

                navigation_events.on("Page.frameRequestedNavigation", navigation_requested)
                page.set_default_navigation_timeout(15000)
                page.set_default_timeout(15000)

                def offer_page(url):
                    if not is_ad_address(url):
                        guard.offer(url)

                def handle_route(route):
                    nonlocal blocked_requests
                    parsed = urlparse(route.request.url)
                    if parsed.scheme not in {"http", "https", "data", "blob", "about"}:
                        blocked_requests += 1
                        route.abort()
                        return
                    # What the person opens is theirs, and so is what that site loads from itself.
                    opening = route.request.is_navigation_request() and route.request.frame == page.main_frame
                    if route.request.resource_type in {"websocket"} or (
                        not opening and site(route.request.url) != site(page.url) and is_ad_address(route.request.url)
                    ):
                        blocked_requests += 1
                        route.abort()
                        return
                    if parsed.scheme in {"http", "https"} and not is_safe_browser_url(route.request.url):
                        blocked_requests += 1
                        route.abort()
                        return
                    if opening and not guard.allows(
                        route.request.url, page.url, form=route.request.method == "POST" or route.request.url == form_target
                    ):
                        offer_page(route.request.url)
                        route.abort("aborted")  # Any other reason would replace the page with an error.
                        return
                    route.continue_()

                def handle_popup_route(route):
                    # Only new windows get here, as the page has its own rules. Nothing is loaded for them, but they get an
                    # empty page: refusing the request can leave a half-open window that holds up everyone who attaches.
                    offer_page(route.request.url)
                    route.fulfill(content_type="text/html", body="")

                # A window may be closed before it asks for its page, and one from a frame is not always announced.
                navigation_events.on("Page.windowOpen", lambda event: offer_page(event["url"]))

                def handle_popup(popup):
                    nonlocal popup_attempts
                    popup_attempts += 1
                    popup.close()

                # Chromium writes files independently of the input worker. CDP events
                # report progress without waiting for the transfer.
                download_events = browser.new_browser_cdp_session()
                download_events.send("Browser.setDownloadBehavior", {
                    "behavior": "allowAndName", "downloadPath": download_dir, "eventsEnabled": True,
                    # The browser is shared, so this folder is only for this session's downloads.
                    "browserContextId": navigation_events.send("Target.getTargetInfo")["targetInfo"]["browserContextId"],
                })

                def download_started(event):
                    guid = event["guid"]
                    if event["frameId"] not in own_frames:
                        return  # Every session in the shared browser hears about every download.
                    if time.monotonic() - last_user_interaction > 8:
                        download_events.send("Browser.cancelDownload", {"guid": guid})
                        return
                    downloads[guid] = {
                        "id": guid, "name": Path(event.get("suggestedFilename") or "download").name,
                        "path": Path(download_dir) / guid, "size": 0, "total": 0,
                        "status": "downloading",
                    }

                def download_progress(event):
                    item = downloads.get(event["guid"])
                    if item is None:
                        return
                    item["size"] = int(event.get("receivedBytes", 0))
                    item["total"] = int(event.get("totalBytes", 0))
                    item["status"] = {"completed": "ready", "canceled": "failed"}.get(event["state"], "downloading")
                    if item["status"] == "ready":
                        # The browser saved it under this name itself, so nothing is left to copy.
                        try:
                            item["size"] = item["path"].stat().st_size
                        except OSError:
                            item["status"] = "failed"

                page.route("**/*", handle_route)
                context.route("**/*", handle_popup_route)
                context.on("page", handle_popup)
                page.on("filechooser", lambda chooser: None)  # Listening keeps the browser from opening its own file window.
                download_events.on("Browser.downloadWillBegin", download_started)
                download_events.on("Browser.downloadProgress", download_progress)
                if self.source_url:
                    # A refusal is shown like any page: it may hold a check that only a person can answer.
                    guard.request(self.source_url)
                    page.goto(self.source_url, wait_until="domcontentloaded")
                page.wait_for_timeout(400)
                self.ready.set()

                misshapen = False
                reshaped, reshapes = 0.0, 0

                def live_picture(event):
                    nonlocal misshapen, reshapes
                    size, viewport = event["metadata"], page.viewport_size
                    misshapen = abs(size["deviceWidth"] - viewport["width"]) > 1 or abs(size["deviceHeight"] - viewport["height"]) > 1
                    if not misshapen:
                        reshapes = 0
                        self.live.show(base64.b64decode(event["data"]))
                    try:
                        navigation_events.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]})
                    except PlaywrightError:
                        pass  # The page closed in the meantime.

                navigation_events.on("Page.screencastFrame", live_picture)
                viewer = None
                last_input = 0.0
                pointer = None

                scroll_target_x = SAFE_BROWSER_VIEWPORT["width"] / 2
                scroll_target_y = SAFE_BROWSER_VIEWPORT["height"] / 2

                def focused_input():
                    for frame in page.frames:
                        try:
                            info = frame.evaluate("""() => {
                          let el = document.activeElement;
                          while (el?.shadowRoot?.activeElement) el = el.shadowRoot.activeElement;
                          const editable = el && !el.disabled && !el.readOnly &&
                            (el.isContentEditable || el.tagName === 'TEXTAREA' ||
                             (el.tagName === 'INPUT' && ['text','search','email','url','tel','number','password'].includes(el.type)));
                          return editable ? {editable: true, password: el.type === 'password', inputmode: el.inputMode ||
                            ({email:'email',url:'url',tel:'tel',number:'decimal'}[el.type] || 'text'),
                            value: el.isContentEditable ? el.innerText : el.value,
                            selection_start: el.selectionStart, selection_end: el.selectionEnd} : null;
                            }""")
                        except PlaywrightError:
                            # Navigation can replace a frame while focus is being inspected.
                            continue
                        if info:
                            return info
                    return {"editable": False}

                def link_at_point(x, y):
                    # Frame bounding boxes use main-frame coordinates, including nested frames.
                    for frame in reversed(page.frames):
                        offset_x = offset_y = 0
                        if frame != page.main_frame:
                            box = frame.frame_element().bounding_box()
                            if not box or not (box['x'] <= x < box['x'] + box['width'] and box['y'] <= y < box['y'] + box['height']):
                                continue
                            offset_x, offset_y = box['x'], box['y']
                        link = frame.evaluate("""({x,y}) => {
                          let el = document.elementFromPoint(x,y);
                          while (el?.shadowRoot) {
                            const child = el.shadowRoot.elementFromPoint(x,y);
                            if (!child || child === el) break;
                            el = child;
                          }
                          const anchor = el?.closest('a[href]');
                          if (!anchor) return null;
                          // Ad scripts lay empty or see-through links over the page.
                          const box = el.getBoundingClientRect();
                          const visible = Boolean(anchor.innerText?.trim() || anchor.querySelector('img, svg, picture, video, canvas'))
                            && box.width * box.height < innerWidth * innerHeight / 2 && el.checkVisibility({opacityProperty: true, visibilityProperty: true});
                          return {url: anchor.href, text: (anchor.textContent || anchor.href).trim().slice(0,300), visible};
                        }""", {"x": x - offset_x, "y": y - offset_y})
                        if link:
                            return link
                    return None

                def scroll_state() -> dict[str, float]:
                    return page.evaluate(
                        """
                        ({x, y}) => {
                          const root = document.scrollingElement || document.documentElement;
                          let target = document.elementFromPoint(x, y);
                          while (target && target !== document.body && target !== root) {
                            const style = getComputedStyle(target);
                            const overflowY = style.overflowY;
                            const scrollable = target.scrollHeight > target.clientHeight + 1
                              && (overflowY === 'auto' || overflowY === 'scroll' || overflowY === 'overlay');
                            if (scrollable) break;
                            target = target.parentElement;
                          }
                          if (!target || target === document.body || target === document.documentElement) {
                            target = root;
                          }
                          return {
                            x: Number(target.scrollLeft) || 0,
                            y: Number(target.scrollTop) || 0,
                            max_x: Math.max(0, target.scrollWidth - target.clientWidth),
                            max_y: Math.max(0, target.scrollHeight - target.clientHeight),
                          };
                        }
                        """,
                        {"x": scroll_target_x, "y": scroll_target_y},
                    )

                def state() -> dict[str, Any]:
                    viewport = page.viewport_size or SAFE_BROWSER_VIEWPORT
                    try:
                        scroll = scroll_state()
                        title = page.title()
                    except PlaywrightError:
                        # A click may start navigation before its new document exists.
                        scroll = {"x": 0, "y": 0, "max_x": 0, "max_y": 0}
                        title = "Opening page…"
                    # A cross-site submission can replace Chromium's active renderer.
                    # Retry only metadata reads, never the input that triggered navigation.
                    for attempt in range(3):
                        try:
                            history = navigation_events.send("Page.getNavigationHistory")
                            break
                        except PlaywrightError:
                            if attempt == 2 or page.is_closed():
                                raise
                            page.wait_for_timeout(50)
                    return {
                        "url": "" if page.url == "about:blank" else page.url,
                        "title": title,
                        "document_id": document_id,
                        "can_go_back": history["currentIndex"] > 0,
                        "can_go_forward": history["currentIndex"] < len(history["entries"]) - 1,
                        "focused_input": focused_input(),
                        "popup_attempts": popup_attempts,
                        "stopped_pages": [{"url": url, "host": urlparse(url).hostname} for url in guard.offers],
                        "blocked_requests": blocked_requests,
                        "magnet_error": magnet_error,
                        "viewport_mode": viewport_mode,
                        "viewport_width": viewport["width"],
                        "viewport_height": viewport["height"],
                        "scroll_x": scroll["x"],
                        "scroll_y": scroll["y"],
                        "scroll_max_x": scroll["max_x"],
                        "scroll_max_y": scroll["max_y"],
                        "scroll_target_x": scroll_target_x,
                        "scroll_target_y": scroll_target_y,
                        "downloads": [
                            {"id": item["id"], "name": item["name"], "kind": item.get("kind", "file"), "size": item["size"], "total": item["total"], "status": item["status"]}
                            for item in downloads.values()
                        ],
                    }

                while True:
                    if time.monotonic() - self.last_activity > SAFE_BROWSER_SESSION_TTL_SECONDS:
                        break
                    if time.monotonic() - cookies_checked > 5:
                        keep_cookies()
                    if misshapen and time.monotonic() - reshaped > .5:
                        # After a new tab covered the page, Chromium draws it at the size of the window. Asking for the same
                        # size again changes nothing, so ask for another one first.
                        reshaped, reshapes, viewport = time.monotonic(), reshapes + 1, page.viewport_size
                        if reshapes > 3:
                            log_event(logging.WARNING, "safe_browser_live_view_failed", error="The picture kept the wrong size.")
                            self.live.stop()  # Single screenshots always have the right size.
                        page.set_viewport_size({"width": viewport["width"], "height": viewport["height"] + 1})
                        page.set_viewport_size(viewport)
                    if viewer is not self.live.viewer:
                        previous, viewer = viewer, self.live.viewer
                        try:
                            if viewer is None:
                                navigation_events.send("Page.stopScreencast")
                            else:
                                if previous is None:
                                    navigation_events.send("Page.startScreencast", {"format": "jpeg", "quality": 75})
                                # A page that is standing still sends nothing by itself.
                                self.live.show(page.screenshot(type="jpeg", quality=75))
                        except PlaywrightError as exc:
                            log_event(logging.WARNING, "safe_browser_live_view_failed", error=str(exc).split("\n", 1)[0])
                            self.live.stop()  # The page falls back to asking for screenshots.
                    try:
                        action, payload, command_response = self.commands.get_nowait()
                    except Empty:
                        # Answer quickly while someone is using the page, and rest otherwise.
                        page.wait_for_timeout(5 if viewer and time.monotonic() - last_input < 2 else 20)
                        continue
                    if action not in {"state", "screenshot"}:
                        last_input = time.monotonic()
                    try:
                        if action == "stop":
                            command_response.put(True)
                            break
                        if action == "screenshot":
                            result = page.screenshot(type="jpeg", quality=75)
                        elif action == "state":
                            result = state()
                        elif action == "click":
                            last_user_interaction = time.monotonic()
                            pointer = (float(payload["x"]), float(payload["y"]))
                            try:
                                link = link_at_point(*pointer)
                            except PlaywrightError:
                                link = None  # The page is changing under the tap.
                            guard.tapped(link["url"] if link and link["visible"] else "")
                            page.mouse.click(*pointer)
                            result = state()
                            result["focused_input"] = focused_input()
                        elif action == "contextmenu":
                            result = state()
                            result["context_link"] = link_at_point(float(payload["x"]), float(payload["y"]))
                        elif action == "scroll":
                            viewport = page.viewport_size or SAFE_BROWSER_VIEWPORT
                            scroll_target_x = min(max(float(payload.get("x", scroll_target_x)), 0), viewport["width"] - 1)
                            scroll_target_y = min(
                                max(float(payload.get("y", scroll_target_y)), 0),
                                viewport["height"] - 1,
                            )
                            if pointer != (scroll_target_x, scroll_target_y):
                                # Every move waits for the browser to draw, which would halve the speed of a long scroll.
                                page.mouse.move(scroll_target_x, scroll_target_y)
                                pointer = (scroll_target_x, scroll_target_y)
                            requested_delta = float(payload.get("delta", 0))
                            before_scroll = scroll_state()
                            page.mouse.wheel(0, requested_delta)
                            # Only the position: the next scroll waits for this answer, and the page reads the rest on its own.
                            scroll = scroll_state()
                            result = {
                                "scroll_y": scroll["y"],
                                "scroll_max_y": scroll["max_y"],
                                "scroll_target_x": scroll_target_x,
                                "scroll_target_y": scroll_target_y,
                                "scroll_requested_delta": requested_delta,
                                "scroll_applied_delta": scroll["y"] - before_scroll["y"],
                            }
                        elif action == "key":
                            last_user_interaction = time.monotonic()
                            key = str(payload.get("key", ""))[:40]
                            if not key:
                                raise ValueError("A key is required.")
                            if key == "Enter":  # Other keys may only scroll.
                                guard.typed()
                            page.keyboard.press(key)
                            result = state()
                            result["focused_input"] = focused_input()
                        elif action == "text":
                            last_user_interaction = time.monotonic()
                            guard.typed()
                            page.keyboard.insert_text(str(payload.get("text", ""))[:2000])
                            result = state()
                        elif action == "edit":
                            last_user_interaction = time.monotonic()
                            guard.typed()
                            text = str(payload.get("text", ""))
                            if len(text) > 100000:
                                raise ValueError("The selected field exceeds the typing limit.")
                            for frame in page.frames:
                                handle = frame.evaluate_handle("""() => {
                                  let el = document.activeElement;
                                  while (el?.shadowRoot?.activeElement) el = el.shadowRoot.activeElement;
                                  return el;
                                }""")
                                try:
                                    element = handle.as_element()
                                    if element and element.evaluate("el => el.matches('input, textarea') || el.isContentEditable") and element.is_editable():
                                        element.fill(text)
                                        element.evaluate("""(el, selection) => {
                                          if (['text','search','url','tel','password'].includes(el.type) || el.tagName === 'TEXTAREA')
                                            el.setSelectionRange(selection.start, selection.end);
                                        }""", {"start": int(payload.get("selection_start", len(text))),
                                              "end": int(payload.get("selection_end", len(text)))})
                                        break
                                finally:
                                    handle.dispose()
                            result = state()
                        elif action == "back":
                            guard.request()
                            page.go_back(wait_until="domcontentloaded")
                            result = state()
                        elif action == "forward":
                            guard.request()
                            page.go_forward(wait_until="domcontentloaded")
                            result = state()
                        elif action == "reload":
                            guard.request()
                            page.reload(wait_until="domcontentloaded")
                            result = state()
                        elif action == "navigate":
                            last_user_interaction = time.monotonic()
                            target = normalize_browser_url(str(payload.get("url", "")))
                            if not is_safe_browser_url(target):
                                raise ValueError("Only public http or https URLs can be opened.")
                            guard.request(target)
                            page.goto(target, wait_until="domcontentloaded")
                            result = state()
                        elif action == "viewport":
                            requested_mode = str(payload.get("mode", ""))
                            if requested_mode not in {"desktop", "mobile"}:
                                raise ValueError("Viewport mode must be desktop or mobile.")
                            viewport_mode = requested_mode
                            page.set_viewport_size(
                                SAFE_BROWSER_MOBILE_VIEWPORT
                                if viewport_mode == "mobile"
                                else SAFE_BROWSER_VIEWPORT
                            )
                            result = state()
                        elif action == "download_copy":
                            download = downloads.get(str(payload.get("download_id", "")))
                            if download is None:
                                raise ValueError("Download not found.")
                            if download.get("status") != "ready":
                                raise ValueError("Download is not ready yet.")
                            if download.get("kind") == "magnet":
                                result = {"name": download["name"], "kind": "magnet", "data": download["uri"]}
                                command_response.put(result)
                                continue
                            if download["size"] > MAX_SUBMISSION_BYTES:
                                raise ValueError("File exceeds the 10 MB submission limit.")
                            with open(download["path"], "rb") as handle:
                                copied = handle.read(MAX_SUBMISSION_BYTES + 1)
                            result = {"name": download["name"], "data": copied}
                        elif action == "download":
                            download = downloads.get(str(payload.get("download_id", "")))
                            if download is None:
                                raise ValueError("Download not found.")
                            if download.get("status") != "ready":
                                raise ValueError("Download is not ready yet.")
                            if download.get("kind") == "magnet":
                                raise ValueError("Magnet links can be sent to a downloader; they are not files.")
                            result = download
                        else:
                            raise ValueError("Unsupported browser action.")
                        command_response.put(result)
                    except BaseException as exc:
                        command_response.put(exc)
                    finally:
                        guard.request_done()
                keep_cookies()
                context.close()
        except BaseException as exc:
            self.error = str(exc)
            self.ready.set()
        finally:
            self.closed = True
            self.live.close()
            self.ready.set()
            with _safe_browser_sessions_lock:
                _safe_browser_sessions.pop(self.id, None)


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
        }
        event = getattr(record, "event", None)
        if event:
            payload["event"] = event

        message = record.getMessage()
        if message and message != event:
            payload["message"] = message

        fields = getattr(record, "fields", {})
        if isinstance(fields, dict):
            payload.update({key: serialize_log_value(value) for key, value in fields.items() if value is not None})

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, sort_keys=True)


def serialize_log_value(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): serialize_log_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [serialize_log_value(item) for item in value]
    return str(value)


def get_logger() -> logging.Logger:
    global _logging_configured

    logger = logging.getLogger("nightfeed")
    level_name = os.environ.get("NIGHTFEED_LOG_LEVEL", "INFO").strip().upper() or "INFO"
    level = getattr(logging, level_name, logging.INFO)

    with _logging_lock:
        logger.setLevel(level)
        if not _logging_configured:
            handler = logging.StreamHandler(sys.stdout)
            handler.setFormatter(JsonLogFormatter())
            logger.handlers.clear()
            logger.addHandler(handler)
            logger.propagate = False
            _logging_configured = True

    return logger


def current_request_id() -> str | None:
    if has_request_context is None or not has_request_context() or g is None:
        return None
    return getattr(g, "request_id", None)


def get_elapsed_ms(started_at: float | None) -> int | None:
    if started_at is None:
        return None
    return int((time.perf_counter() - started_at) * 1000)


def log_event(level: int, event: str, *, exc_info: Any = None, **fields: Any) -> None:
    if "request_id" not in fields:
        request_id = current_request_id()
        if request_id:
            fields["request_id"] = request_id
    get_logger().log(level, event, extra={"event": event, "fields": fields}, exc_info=exc_info)


def request_route_pattern() -> str | None:
    if request is None or has_request_context is None or not has_request_context():
        return None
    if request.url_rule is not None:
        return request.url_rule.rule
    return sanitize_request_path(request.path)


def sanitize_request_path(path: str) -> str:
    path = re.sub(r"/feeds/[^/]+\.xml", "/feeds/<token>.xml", path)
    return re.sub(r"/feeds/[^/]+/view", "/feeds/<token>/view", path)


def request_client_ip() -> str | None:
    if request is None or has_request_context is None or not has_request_context():
        return None
    if request.access_route:
        return request.access_route[0]
    return request.remote_addr


def source_host(source_url: str) -> str:
    return urlparse(source_url).netloc


def normalize_browser_url(value: str) -> str:
    value = value.strip()
    if value.startswith("//"):
        return "https:" + value
    if value and "://" not in value and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", value):
        return "https://" + value
    return value


def is_safe_browser_url(value: str) -> bool:
    parsed = urlparse(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith(".localhost"):
        return False
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return True
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def create_safe_browser_session(source_url: str, profile_id: int | None = None, item_id: int | None = None) -> SafeBrowserSession:
    ad_hosts.refresh()
    if not (source_url == "" and profile_id is None and item_id is None) and not is_safe_browser_url(source_url):
        raise RuntimeError("Only public http or https URLs can be opened safely.")
    session = SafeBrowserSession(source_url, profile_id, item_id)
    session.start()
    with _safe_browser_sessions_lock:
        _safe_browser_sessions[session.id] = session
    return session


def get_safe_browser_session(session_id: str, profile_id: int | None = None, item_id: int | None = None) -> SafeBrowserSession | None:
    with _safe_browser_sessions_lock:
        session = _safe_browser_sessions.get(session_id)
    if session is None or session.closed:
        return None
    if session.profile_id != profile_id or session.item_id != item_id:
        return None
    return session


def token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def create_app(test_config: dict[str, Any] | None = None) -> Flask:
    if (
        render_template is None
        or request is None
        or redirect is None
        or url_for is None
        or g is None
        or jsonify is None
        or send_file is None
    ):
        raise RuntimeError("Flask is required to run the web application.")

    app = Flask(__name__)
    try:
        app.jinja_env.globals["app_version"] = package_version("nightfeed")
    except PackageNotFoundError:
        app.jinja_env.globals["app_version"] = "development"

    db_path = Path(os.environ.get("NIGHTFEED_DATABASE_PATH", "data/rss_site_bridge.db"))
    start_scheduler = os.environ.get("NIGHTFEED_START_SCHEDULER", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    app.config.update(
        DATABASE_PATH=db_path,
        START_SCHEDULER=start_scheduler,
        TESTING=False,
    )
    if test_config:
        app.config.update(test_config)

    init_db(Path(app.config["DATABASE_PATH"]))
    shared_browser.profile = Path(app.config["DATABASE_PATH"]).with_suffix(".browser").absolute()
    if not app.config.get("TESTING"):
        ad_hosts.use(Path(app.config["DATABASE_PATH"]).with_suffix(".adlist").absolute())
    shared_browser.timezone = lambda: get_app_settings(Path(app.config["DATABASE_PATH"])).timezone_name
    from .auth import register as register_auth, same_origin
    register_auth(app)
    register_downloaders(app, get_safe_browser_session)
    register_push(app)
    from .assistant import register as register_assistant
    register_assistant(app)
    from .oauth import register as register_oauth
    register_oauth(app)
    from .tasks import register as register_tasks
    register_tasks(app)
    topic_signer = URLSafeTimedSerializer(encryption_key(Path(app.config["DATABASE_PATH"])), salt="nightfeed-topic-seen")
    view_signer = URLSafeTimedSerializer(encryption_key(Path(app.config["DATABASE_PATH"])), salt="nightfeed-timeline-view")
    undo_signer = URLSafeTimedSerializer(encryption_key(Path(app.config["DATABASE_PATH"])), salt="nightfeed-topic-seen-undo")

    @app.context_processor
    def topic_context():
        return {"topic_csrf": topic_signer.dumps("seen")}

    @app.context_processor
    def navigation_context():
        # Called only by signed-in pages, so sign-in screens never read feed names.
        return {"navigation": lambda: navigation_summary(Path(app.config["DATABASE_PATH"])), "alerts": current_alerts}

    app.add_template_filter(feed_problem, "feed_problem")
    app.add_template_filter(topic_label, "topic_label")

    def current_alerts() -> list[dict[str, Any]]:
        from .assistant import access_from_request
        from .tasks import list_tasks

        try:
            return [item for item in list_tasks(Path(app.config["DATABASE_PATH"]), access_from_request()) if item["state"] in {"active", "paused"}]
        except ValueError:
            return []

    @app.post("/api/topics/seen")
    def topics_seen_route():
        try:
            if topic_signer.loads(request.headers.get("X-CSRF-Token", ""), max_age=86400) != "seen":
                raise BadSignature("Invalid token")
        except BadSignature:
            return jsonify(error="Reload the page to update topic visibility."), 403
        if not same_origin():
            return jsonify(error="Cross-origin requests are not allowed."), 403
        payload = request.get_json(silent=True)
        ids = payload.get("ids") if isinstance(payload, dict) else None
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100 or any(type(value) is not int or not 0 < value < 2**63 for value in ids):
            return jsonify(error="Provide between 1 and 100 topic IDs."), 400
        revisions = payload.get("revisions", {})
        if not isinstance(revisions, dict) or len(revisions) > 100 or any(not isinstance(value, str) or len(value) > 64 for value in revisions.values()):
            return jsonify(error="Invalid topic revisions."), 400
        return jsonify(seen=mark_topics_seen(Path(app.config["DATABASE_PATH"]), ids, revisions))

    @app.post("/api/topics/<int:item_id>/save")
    def topic_save_route(item_id: int):
        if not 0 < item_id < 2**63:
            return jsonify(error="Invalid topic ID."), 400
        try:
            if topic_signer.loads(request.headers.get("X-CSRF-Token", ""), max_age=86400) != "seen":
                raise BadSignature("Invalid token")
        except BadSignature:
            return jsonify(error="Reload the page to save topics."), 403
        if not same_origin():
            return jsonify(error="Cross-origin requests are not allowed."), 403
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or type(payload.get("saved")) is not bool:
            return jsonify(error="Provide a saved state."), 400
        with closing(connect_db(Path(app.config["DATABASE_PATH"]))) as conn:
            row = conn.execute("SELECT id FROM feed_items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                return jsonify(error="Topic not found."), 404
            conn.execute("UPDATE feed_items SET saved_at = ? WHERE id = ?", (utcnow_text() if payload["saved"] else None, item_id))
            conn.commit()
        return jsonify(saved=payload["saved"], saved_count=navigation_summary(Path(app.config["DATABASE_PATH"]))["saved_count"])

    @app.post("/api/topics/seen-all")
    def topics_seen_all_route():
        try:
            if topic_signer.loads(request.headers.get("X-CSRF-Token", ""), max_age=86400) != "seen":
                raise BadSignature("Invalid token")
            payload = request.get_json(silent=True)
            token = payload.get("browse", "") if isinstance(payload, dict) else ""
            if not isinstance(token, str):
                raise BadSignature("Invalid view")
            view = view_signer.loads(token, max_age=7200)
        except BadSignature:
            return jsonify(error="Reload the timeline to mark topics seen."), 403
        if not same_origin():
            return jsonify(error="Cross-origin requests are not allowed."), 403
        # The exact timestamp identifies this action, so Undo restores only what it changed.
        marked_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        with closing(connect_db(Path(app.config["DATABASE_PATH"]))) as conn:
            count = conn.execute("UPDATE feed_items SET seen_at = ? WHERE seen_at IS NULL AND id <= ?", (marked_at, view["ceiling"])).rowcount
            conn.commit()
        return jsonify(seen=count, undo=undo_signer.dumps(marked_at))

    @app.post("/api/topics/seen-all/undo")
    def topics_seen_all_undo_route():
        try:
            if topic_signer.loads(request.headers.get("X-CSRF-Token", ""), max_age=86400) != "seen":
                raise BadSignature("Invalid token")
            payload = request.get_json(silent=True)
            token = payload.get("undo", "") if isinstance(payload, dict) else ""
            if not isinstance(token, str):
                raise BadSignature("Invalid undo")
            marked_at = undo_signer.loads(token, max_age=600)
        except BadSignature:
            return jsonify(error="This can no longer be undone."), 403
        if not same_origin():
            return jsonify(error="Cross-origin requests are not allowed."), 403
        with closing(connect_db(Path(app.config["DATABASE_PATH"]))) as conn:
            count = conn.execute("UPDATE feed_items SET seen_at = NULL WHERE seen_at = ?", (marked_at,)).rowcount
            conn.commit()
        return jsonify(restored=count)
    if app.config.get("START_SCHEDULER") and not app.config.get("TESTING"):
        ensure_scheduler(app)
    log_event(
        logging.INFO,
        "app_initialized",
        database_path=Path(app.config["DATABASE_PATH"]),
        scheduler_enabled=bool(app.config.get("START_SCHEDULER")) and not bool(app.config.get("TESTING")),
        testing=bool(app.config.get("TESTING")),
    )

    @app.before_request
    def load_app_settings_into_context() -> None:
        g.request_started_at = time.perf_counter()
        g.request_id = request.headers.get(REQUEST_ID_HEADER, "").strip() or secrets.token_hex(8)
        g.app_settings = get_app_settings(Path(app.config["DATABASE_PATH"]))
        g.unread_notification_count = count_unread_notifications(Path(app.config["DATABASE_PATH"]))
        log_event(
            logging.INFO,
            "request_started",
            request_id=g.request_id,
            method=request.method,
            route=request_route_pattern(),
            path=sanitize_request_path(request.path),
            remote_addr=request_client_ip(),
            forwarded_for=request.headers.get("X-Forwarded-For"),
            user_agent=request.user_agent.string,
            content_length=request.content_length,
            content_type=request.content_type,
            query_keys=sorted(request.args.keys()),
        )

    @app.after_request
    def log_request_response(response: Response) -> Response:
        response.headers[REQUEST_ID_HEADER] = getattr(g, "request_id", "")
        log_event(
            logging.INFO,
            "request_completed",
            request_id=getattr(g, "request_id", None),
            method=request.method,
            route=request_route_pattern(),
            path=sanitize_request_path(request.path),
            status_code=response.status_code,
            duration_ms=get_elapsed_ms(getattr(g, "request_started_at", None)),
            response_bytes=None if response.is_streamed else response.calculate_content_length(),
        )
        return response

    @app.teardown_request
    def log_request_exception(exc: BaseException | None) -> None:
        if exc is None:
            return
        log_event(
            logging.ERROR,
            "request_failed",
            exc_info=(type(exc), exc, exc.__traceback__),
            request_id=getattr(g, "request_id", None),
            method=request.method,
            route=request_route_pattern(),
            path=sanitize_request_path(request.path),
            duration_ms=get_elapsed_ms(getattr(g, "request_started_at", None)),
            error=str(exc),
            exception_type=type(exc).__name__,
        )

    @app.template_filter("local_datetime")
    def local_datetime_filter(value: str | datetime, mode: str = "") -> Markup:
        if not value:
            return Markup("Never")
        try:
            dt = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return Markup(f'<time datetime="{escape(dt.isoformat())}" data-local-time{'=' + escape(mode) if mode else ''}>{escape(humanize_datetime(dt))}</time>')
        except ValueError:
            return Markup(escape(str(value)))

    @app.template_filter("human_datetime")
    def human_datetime_filter(value: str | datetime, mode: str = "") -> Markup:
        """Modes "since" and "next" read as part of a sentence: "3 hours ago", "at 12:00 PM"."""
        return local_datetime_filter(value, mode)

    @app.template_filter("next_refresh_datetime")
    def next_refresh_datetime_filter(profile: StoredProfile) -> Markup:
        due = get_next_refresh_at(profile)
        return local_datetime_filter(due) if due else Markup(humanize_next_refresh(profile))

    def parse_feed_request(values: Any, existing_profile: StoredProfile | None = None) -> FeedRequest:
        values = values.copy()
        values["schedule_timezone"] = g.app_settings.timezone_name
        return parse_request_values(values, existing_profile=existing_profile)

    def render_compose_page(
        *,
        form: dict[str, str],
        preview: list[FeedEntry],
        error: str | None,
    ) -> str:
        return render_template(
            "compose.html",
            profiles=list_profiles(Path(app.config["DATABASE_PATH"])),
            form=form,
            preview=preview,
            error=error,
            smtp_enabled=getattr(g, "app_settings", AppSettings()).smtp_enabled,
            failure_notification_labels=FAILURE_NOTIFICATION_LABELS,
            failure_notification_samples=FAILURE_NOTIFICATION_SAMPLES,
            failure_notification_categories=FAILURE_NOTIFICATION_CATEGORIES,
        )

    def serialize_preview(entries: list[FeedEntry]) -> list[dict[str, str]]:
        return [
            {
                "title": entry.title,
                "link": entry.link,
            }
            for entry in entries
        ]

    def sse_event(event_name: str, payload: dict[str, Any]) -> str:
        return f"event: {event_name}\ndata: {json.dumps(payload)}\n\n"

    def stream_preview_response(config: FeedRequest) -> Response:
        event_queue: Queue[str | None] = Queue()
        preview_started_at = time.perf_counter()
        preview_request_id = current_request_id()

        log_event(
            logging.INFO,
            "preview_stream_started",
            request_id=preview_request_id,
            source_host=source_host(config.source_url),
            fetch_mode=config.fetch_mode,
            max_items=config.max_items,
        )

        def emit_progress_event(title: str, detail: str) -> None:
            event_queue.put(
                sse_event(
                    "stage",
                    {
                        "title": title,
                        "detail": detail,
                    },
                )
            )

        def run_preview_job() -> None:
            try:
                event_queue.put(
                    sse_event(
                        "stage",
                        {
                            "title": "Validating request",
                            "detail": "Checking the source URL, selectors, and filters.",
                        },
                    )
                )
                preview = extract_feed_entries(
                    config,
                    progress=emit_progress_event,
                )
                log_event(
                    logging.INFO,
                    "preview_stream_completed",
                    request_id=preview_request_id,
                    source_host=source_host(config.source_url),
                    fetch_mode=config.fetch_mode,
                    entry_count=len(preview),
                    duration_ms=get_elapsed_ms(preview_started_at),
                )
                event_queue.put(
                    sse_event(
                        "result",
                        {
                            "items": serialize_preview(preview),
                            "error": None,
                        },
                    )
                )
            except (ValueError, RuntimeError) as exc:
                log_event(
                    logging.WARNING,
                    "preview_stream_failed",
                    request_id=preview_request_id,
                    source_host=source_host(config.source_url),
                    fetch_mode=config.fetch_mode,
                    duration_ms=get_elapsed_ms(preview_started_at),
                    error=str(exc),
                )
                event_queue.put(sse_event("error", {"error": str(exc)}))
            finally:
                event_queue.put(sse_event("done", {}))
                event_queue.put(None)

        Thread(target=run_preview_job, daemon=True).start()

        @stream_with_context
        def generate():
            while True:
                chunk = event_queue.get()
                if chunk is None:
                    break
                yield chunk

        return Response(
            generate(),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    def render_detail_page(
        *,
        profile: StoredProfile,
        edit_form: dict[str, str] | None = None,
        edit_error: str | None = None,
        preview: list[FeedEntry] | None = None,
        preview_error: str | None = None,
        purged: bool = False,
        selected_item_id: int | None = None,
        selected_item_page: int | None = None,
    ) -> str:
        settings = getattr(g, "app_settings", AppSettings())
        view = request.args.get("view", "items")
        if edit_error or preview_error or request.args.get("preview") == "1":
            view = "configuration"
        if view not in {"items", "configuration", "rss"}:
            view = "items"
        if selected_item_id is not None:
            view = "items"
        page = selected_item_page or pagination_page(profile.item_count)
        form = {
            name: getattr(profile, name)
            for name in load_form()
            if hasattr(profile, name)
        }
        form["notify_on_success"] = "1" if profile.notify_on_success else ""
        form["notify_failure_categories"] = ",".join(profile.notify_failure_categories)
        form.update(edit_form or {})
        return render_template(
            "detail.html",
            schedule_choices=SCHEDULE_CHOICES,
            profiles=list_profiles(Path(app.config["DATABASE_PATH"])),
            profile=profile,
            items=list_feed_items(Path(app.config["DATABASE_PATH"]), profile.id, 25, (page - 1) * 25),
            page=page,
            selected_item_id=selected_item_id,
            pages=max(1, (profile.item_count + 24) // 25),
            feed_url=build_feed_url(request.url_root, profile.feed_token, settings.public_base_url),
            edit_error=edit_error,
            edit_form=edit_form or {},
            form=form,
            view=view,
            created=request.args.get("created") == "1",
            saved=request.args.get("saved") == "1",
            fixed=request.args.get("fixed") == "1",
            preview=preview or [],
            preview_error=preview_error,
            purged=purged,
            smtp_enabled=settings.smtp_enabled,
            failure_notification_labels=FAILURE_NOTIFICATION_LABELS,
            failure_notification_samples=FAILURE_NOTIFICATION_SAMPLES,
            failure_notification_categories=FAILURE_NOTIFICATION_CATEGORIES,
        )

    @app.get("/feeds")
    def index() -> str:
        profiles = list_profiles(Path(app.config["DATABASE_PATH"]))
        return render_template("index.html", profiles=profiles)

    @app.get("/")
    def timeline():
        db_path = Path(app.config["DATABASE_PATH"])
        profiles = list_profiles(db_path)
        selected = [int(v) for v in request.args.getlist("feed") if v.isdigit()]
        query = request.args.get("q", "").strip()
        new_only = request.args.get("new_only") == "1"
        saved_only = request.args.get("saved_only") == "1"
        sort = request.args.get("sort", "new")
        orders = {"new": "is_new DESC, i.discovered_at DESC, i.id DESC", "recent": "i.discovered_at DESC, i.id DESC", "oldest": "i.discovered_at ASC, i.id ASC", "priority": "p.priority DESC, i.discovered_at DESC, i.id DESC", "title": "i.title COLLATE NOCASE, i.id DESC"}
        if sort not in orders:
            sort = "new"
        view_token = request.args.get("browse", "")
        try:
            view = view_signer.loads(view_token, max_age=7200)
        except BadSignature:
            with closing(connect_db(db_path)) as conn:
                ceiling = conn.execute("SELECT COALESCE(MAX(id), 0) FROM feed_items").fetchone()[0]
            view = {"started_at": utcnow_text(), "ceiling": ceiling}
            view_token = view_signer.dumps(view)
        where = " WHERE i.id <= ?"
        params = [view["ceiling"]]
        if new_only:
            where += " AND (i.seen_at IS NULL OR i.seen_at >= ?)"
            params.append(view["started_at"])
        if saved_only:
            where += " AND i.saved_at IS NOT NULL"
        if selected:
            where += " AND p.id IN (" + ",".join("?" for _ in selected) + ")"
            params.extend(selected)
        if query:
            where += " AND (instr(lower(i.title), lower(?)) > 0 OR instr(lower(i.summary), lower(?)) > 0 OR instr(lower(i.link), lower(?)) > 0)"
            params.extend([query] * 3)
        source = " FROM feed_items i JOIN profiles p ON p.id=i.profile_id" + where
        with closing(connect_db(db_path)) as conn:
            grouping.register(conn)
            # Pages hold titles, not items: the first match in the chosen order stands for its group.
            matched = "WITH matched AS (SELECT i.*, p.feed_title, p.priority, (i.seen_at IS NULL OR i.seen_at >= ?) AS is_new, topic_group(i.title, i.link) AS group_key" + source + ")"
            params = [view["started_at"], *params]
            total, new_total = conn.execute(matched + " SELECT COUNT(DISTINCT group_key), COUNT(DISTINCT CASE WHEN is_new THEN group_key END) FROM matched", params).fetchone()
            page = pagination_page(total)
            order = orders[sort].replace("p.", "i.")
            items = conn.execute(matched + ", ranked AS (SELECT i.*, ROW_NUMBER() OVER (PARTITION BY group_key ORDER BY " + order + ") AS position, MAX(is_new) OVER (PARTITION BY group_key) AS group_new FROM matched i) SELECT * FROM ranked i WHERE position = 1 ORDER BY " + order + " LIMIT 25 OFFSET ?", [*params, (page - 1) * 25]).fetchall()
            # Related items ignore the search and filters, so a group always shows everything known about its title.
            related = conn.execute("SELECT i.*, p.feed_title, (i.seen_at IS NULL OR i.seen_at >= ?) AS is_new, topic_group(i.title, i.link) AS group_key FROM feed_items i JOIN profiles p ON p.id=i.profile_id WHERE i.id <= ? AND group_key IN (SELECT value FROM json_each(?)) ORDER BY i.discovered_at DESC, i.id DESC",
                                   [view["started_at"], view["ceiling"], json.dumps([item["group_key"] for item in items])]).fetchall()
        items = [dict(item) for item in items]
        related = [dict(item) for item in related]
        for item in items + related:
            item["is_updated"] = bool(item["seen_at"] and item["updated_at"] and item["updated_at"] > item["seen_at"] and (not item["update_seen_at"] or item["update_seen_at"] < item["updated_at"] or item["update_seen_at"] >= view["started_at"]))
            item["topic_changes"] = json.loads(item["changes_json"])
            item["label"] = topic_label(item["title"])
        for item in items:
            item["related"] = [other for other in related if other["group_key"] == item["group_key"] and other["id"] != item["id"]]
            item["is_new"] = item["group_new"]
            item["group_updated"] = any(other["is_updated"] for other in [item, *item["related"]])
            item["label"] = group_label([item, *item["related"]])
            item["feed_count"] = len({other["profile_id"] for other in [item, *item["related"]]})
            # Seeing the title counts for its new or changed related items, too.
            item["unseen_related"] = {other["id"]: other["updated_at"] or "" for other in item["related"] if other["is_new"] or other["is_updated"]}
        def page_url(number):
            return url_for("timeline", q=query, sort=sort, feed=selected, page=number, browse=view_token, new_only="1" if new_only else None, saved_only="1" if saved_only else None)
        scope = [profile for profile in profiles if not selected or profile.id in selected]
        upcoming = [due for due in map(get_next_refresh_at, scope) if due]
        return render_template("timeline.html", scope=scope, new_total=new_total,
                               checked_at=max((profile.last_refreshed_at for profile in scope if profile.last_refreshed_at), default=None),
                               next_check=min(upcoming, default=None), profiles=profiles, items=items, selected=selected, query=query, sort=sort, total=total, page=page, pages=max(1, (total + 24)//25), page_url=page_url, browse=view_token, new_only=new_only, saved_only=saved_only,
                               followed=request.args.get("followed") == "1")

    @app.get("/notifications")
    def notifications_route() -> str:
        status_filter = request.args.get("status", "all").strip().lower()
        if status_filter not in {"unread", "all"}:
            status_filter = "all"
        db_path = Path(app.config["DATABASE_PATH"])
        return render_template(
            "notifications.html",
            notifications=list_notifications(db_path, unread_only=status_filter == "unread"),
            status_filter=status_filter,
            unread_count=count_unread_notifications(db_path),
            failure_notification_labels=FAILURE_NOTIFICATION_LABELS,
        )

    @app.post("/notifications/<int:notification_id>/read")
    def mark_notification_read_route(notification_id: int) -> Response:
        mark_notification_read(Path(app.config["DATABASE_PATH"]), notification_id)
        return redirect(url_for("notifications_route", status=request.form.get("status", "all")))

    @app.get("/notifications/<int:notification_id>")
    def notification_detail_route(notification_id: int):
        db_path = Path(app.config["DATABASE_PATH"])
        notification = get_notification(db_path, notification_id)
        if notification is None:
            return Response("Notification not found.", status=404)
        if request.method == "GET" and not notification.read_at:
            mark_notification_read(db_path, notification_id)
            notification = get_notification(db_path, notification_id) or notification
            g.unread_notification_count = count_unread_notifications(db_path)
        try:
            report = json.loads(notification.metadata_json)
        except (ValueError, TypeError):
            report = {}
        if not isinstance(report, dict):
            report = {}
        changes = report.get("changes", [])
        if isinstance(changes, list) and notification.profile_id:
            links = [entry["link"] for entry in changes if isinstance(entry, dict) and isinstance(entry.get("link"), str)]
            if links:
                with closing(connect_db(db_path)) as conn:
                    rows = conn.execute("SELECT id, link, title, summary, seen_at, saved_at, updated_at, update_seen_at FROM feed_items WHERE profile_id = ? AND link IN (" +
                                        ",".join("?" for _ in links) + ")", [notification.profile_id, *links]).fetchall()
                item_ids = {row["link"]: row["id"] for row in rows}
                seen_times = {row["link"]: row["seen_at"] for row in rows}
                live_items = {row["link"]: row for row in rows}
                for entry in changes:
                    if isinstance(entry, dict):
                        entry["item_id"] = item_ids.get(entry.get("link"))
                        entry["seen_at"] = seen_times.get(entry.get("link"))
                        live = live_items.get(entry.get("link"))
                        entry["id"] = entry["item_id"]
                        entry["saved_at"] = live["saved_at"] if live else None
                        # A historical report can acknowledge only the revision it shows.
                        entry["updated_at"] = live["updated_at"] if live and live["title"] == entry.get("title") and (live["summary"] or "") == (entry.get("summary") or "") else None
                        entry["is_updated"] = False
                        entry["topic_changes"] = []
        status = "unread" if request.args.get("status") == "unread" else "all"
        return render_template("notification_detail.html", notification=notification, report=report,
                               profile=get_profile_by_id(db_path, notification.profile_id) if notification.profile_id else None,
                               status_filter=status, failure_notification_labels=FAILURE_NOTIFICATION_LABELS)

    @app.post("/notifications/read-all")
    def mark_all_notifications_read_route() -> Response:
        mark_all_notifications_read(Path(app.config["DATABASE_PATH"]))
        return redirect(url_for("notifications_route", status="all"))

    @app.post("/notifications/<int:notification_id>/delete")
    def delete_notification_route(notification_id: int) -> Response:
        delete_notification(Path(app.config["DATABASE_PATH"]), notification_id)
        return redirect(url_for("notifications_route", status=request.form.get("status", "all")))

    @app.post("/notifications/delete-read")
    def delete_read_notifications_route() -> Response:
        delete_read_notifications(Path(app.config["DATABASE_PATH"]))
        return redirect(url_for("notifications_route", status=request.form.get("status", "all")))

    def render_follow_page(address: str = "", *, problem: dict[str, Any] | None = None, lists: list[Any] | None = None, choice: int = 0) -> str:
        found = lists[choice] if lists else None
        manual = {"source_url": address, "manual": "1"}
        already = None
        if found is not None:
            manual |= {name: getattr(found.config, name) for name in ("feed_title", "source_url", "item_selector", "title_selector", "link_selector", "fetch_mode")}
            pages = {address.rstrip("/"), found.config.source_url.rstrip("/")}
            already = next((item for item in list_profiles(Path(app.config["DATABASE_PATH"])) if item.source_url.rstrip("/") in pages), None)
        return render_template(
            "follow.html",
            address=address,
            problem=problem,
            found=found,
            already=already,
            others=[{"index": index, "titles": [entry.title for entry in item.entries[:2]]} for index, item in enumerate(lists or []) if index != choice],
            schedule_choices=SCHEDULE_CHOICES,
            manual_url=url_for("compose_route", **manual),
        )

    @app.get("/compose/check")
    def follow_check_reload() -> Response:
        return redirect(url_for("compose_route"))

    @app.post("/compose/check")
    def follow_check_route() -> Response | str | tuple[str, int]:
        from .feed_problems import explain_page

        address = request.form.get("url", "").strip()
        if address and "://" not in address:
            address = "https://" + address
        try:
            address = normalize_source_url(address)
            if re.search(r"\s", address) or not urlparse(address).hostname:
                raise ValueError("The address is not a web address.")
        except ValueError:
            return render_follow_page(address, problem=explain_page("address")), 400
        lists, error = look_for_lists(address)
        if not lists:
            log_event(logging.WARNING, "follow_check_failed", source_host=source_host(address), error=error)
            return render_follow_page(address, problem=explain_page(classify_refresh_error(ValueError(error)) if error else "", error)), 422
        choice = request.form.get("choice", "0")
        return render_follow_page(address, lists=lists, choice=int(choice) if choice.isascii() and choice.isdigit() and int(choice) < len(lists) else 0)

    @app.get("/compose")
    def compose_route() -> str:
        if not request.args:
            return render_follow_page()
        form = load_form()
        preview: list[FeedEntry] = []
        error = None
        form_values = feed_form_values(request.args)
        form_values.pop("preview", None)
        form_values.pop("manual", None)
        if form_values:
            form = form | form_values
        if request.args.get("preview") == "1":
            try:
                config = parse_feed_request(form_values)
                preview = extract_feed_entries(config)
            except (ValueError, RuntimeError) as exc:
                error = str(exc)
                log_event(logging.WARNING, "compose_preview_failed", error=str(exc))

        return render_compose_page(form=form, preview=preview, error=error)

    @app.post("/preview")
    def compose_preview_route() -> Response:
        try:
            config = parse_feed_request(request.form)
            preview = extract_feed_entries(config)
            log_event(
                logging.INFO,
                "preview_completed",
                preview_scope="compose",
                source_host=source_host(config.source_url),
                fetch_mode=config.fetch_mode,
                entry_count=len(preview),
            )
            return jsonify({"items": serialize_preview(preview), "error": None})
        except (ValueError, RuntimeError) as exc:
            log_event(logging.WARNING, "preview_failed", preview_scope="compose", error=str(exc))
            return jsonify({"items": [], "error": str(exc)}), 400

    @app.get("/preview/stream")
    def compose_preview_stream_route() -> Response:
        try:
            config = parse_feed_request(request.args)
        except (ValueError, RuntimeError) as exc:
            log_event(logging.WARNING, "preview_stream_request_invalid", preview_scope="compose", error=str(exc))
            return Response(
                sse_event("error", {"error": str(exc)}) + sse_event("done", {}),
                mimetype="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                },
            )
        return stream_preview_response(config)

    @app.get("/settings")
    def settings_route() -> str:
        return render_template(
            "settings.html",
            settings=getattr(g, "app_settings", AppSettings()),
            error=None,
            saved=request.args.get("saved") == "1",
            test_sent=request.args.get("test_sent") == "1",
            test_error=request.args.get("test_error", "").strip(),
        )

    @app.post("/settings")
    def update_settings_route() -> Response | tuple[str, int]:
        try:
            settings = update_settings_route_from_form(Path(app.config["DATABASE_PATH"]), request.form)
            g.app_settings = settings
            log_event(
                logging.INFO,
                "settings_updated",
                timezone_name=settings.timezone_name,
                public_base_url_host=source_host(settings.public_base_url) if settings.public_base_url else None,
                smtp_enabled=settings.smtp_enabled,
                smtp_host=settings.smtp_host or None,
                smtp_port=settings.smtp_port if settings.smtp_enabled else None,
                smtp_use_tls=settings.smtp_use_tls if settings.smtp_enabled else None,
                smtp_to_email=settings.smtp_to_email or None,
            )
            return redirect(url_for("settings_route", saved=1))
        except ValueError as exc:
            log_event(logging.WARNING, "settings_update_failed", error=str(exc))
            return (
                render_template(
                    "settings.html",
                    settings=settings_from_form(request.form),
                    error=str(exc),
                    saved=False,
                    test_sent=False,
                    test_error="",
                ),
                400,
            )

    @app.post("/settings/test-email")
    def send_test_email_route() -> Response | tuple[str, int]:
        try:
            settings = validate_settings_form(Path(app.config["DATABASE_PATH"]), request.form)
            g.app_settings = settings
            if not smtp_configured(settings):
                raise ValueError("Enable SMTP notifications and complete all required SMTP fields before sending a test email.")
            send_test_email(settings)
            log_event(
                logging.INFO,
                "settings_test_email_sent",
                smtp_host=settings.smtp_host,
                smtp_port=settings.smtp_port,
                smtp_use_tls=settings.smtp_use_tls,
                smtp_to_email=settings.smtp_to_email,
            )
            return render_template(
                "settings.html",
                settings=settings_from_form(request.form),
                error=None,
                saved=False,
                test_sent=True,
                test_error="",
            )
        except (ValueError, RuntimeError, OSError, smtplib.SMTPException) as exc:
            log_event(logging.WARNING, "settings_test_email_failed", error=str(exc))
            return (
                render_template(
                    "settings.html",
                    settings=settings_from_form(request.form),
                    error=None,
                    saved=False,
                    test_sent=False,
                    test_error=str(exc),
                ),
                400,
            )

    @app.post("/profiles")
    def create_profile_route() -> Response:
        try:
            config = parse_feed_request(request.form)
            profile = create_profile(Path(app.config["DATABASE_PATH"]), config)
            log_event(
                logging.INFO,
                "profile_created",
                profile_id=profile.id,
                feed_title=profile.feed_title,
                source_host=source_host(profile.source_url),
                fetch_mode=profile.fetch_mode,
                refresh_interval_minutes=profile.refresh_interval_minutes,
                cron_expression=profile.cron_expression,
                schedule_timezone=profile.schedule_timezone,
                priority=profile.priority,
                max_items=profile.max_items,
            )
            if request.form.get("follow") == "1":
                # The items were just shown, so fetch them now instead of at the first scheduled check.
                try:
                    refresh_profile(Path(app.config["DATABASE_PATH"]), profile.id)
                except (ValueError, RuntimeError) as exc:
                    log_event(logging.WARNING, "profile_first_refresh_failed", profile_id=profile.id, error=str(exc))
                    return redirect(url_for("profile_detail", profile_id=profile.id))
                return redirect(url_for("timeline", feed=profile.id, followed=1))
            return redirect(url_for("profile_detail", profile_id=profile.id, created=1))
        except (ValueError, RuntimeError) as exc:
            log_event(
                logging.WARNING,
                "profile_create_failed",
                error=str(exc),
                source_host=source_host(request.form.get("source_url", "")) if request.form.get("source_url") else None,
                fetch_mode=request.form.get("fetch_mode", "") or None,
            )
            return (
                render_compose_page(
                    form=load_form() | feed_form_values(request.form),
                    preview=[],
                    error=str(exc),
                ),
                400,
            )

    @app.get("/profiles/<int:profile_id>/clone")
    def clone_profile_route(profile_id: int) -> Response:
        profile = get_profile_by_id(Path(app.config["DATABASE_PATH"]), profile_id)
        if profile is None:
            log_event(logging.WARNING, "profile_clone_failed", profile_id=profile_id, error="Profile not found.")
            return Response("Profile not found.", status=404, mimetype="text/plain; charset=utf-8")
        clone_title = build_clone_title(Path(app.config["DATABASE_PATH"]), profile.feed_title)
        log_event(logging.INFO, "profile_clone_requested", profile_id=profile_id, clone_title=clone_title)
        return redirect(
            url_for(
                "compose_route",
                feed_title=clone_title,
                source_url=profile.source_url,
                item_selector=profile.item_selector,
                title_selector=profile.title_selector,
                link_selector=profile.link_selector,
                summary_selector=profile.summary_selector,
                filter_rules=profile.filter_rules,
                exclude_filter_rules=profile.exclude_filter_rules,
                max_items=profile.max_items,
                refresh_interval_minutes=profile.refresh_interval_minutes,
                cron_expression=profile.cron_expression,
                schedule_timezone=profile.schedule_timezone,
                priority=profile.priority,
                fetch_mode=profile.fetch_mode,
                notify_on_success="1" if profile.notify_on_success else "",
                notify_on_failure="1" if profile.notify_on_failure else "",
                notify_failure_categories=",".join(profile.notify_failure_categories),
            )
        )

    @app.post("/profiles/<int:profile_id>/refresh")
    def refresh_profile_route(profile_id: int) -> Response:
        log_event(
            logging.INFO,
            "profile_manual_refresh_requested",
            profile_id=profile_id,
            request_kind="ajax" if request.headers.get("X-Requested-With") == "XMLHttpRequest" else "browser",
        )
        try:
            changes = refresh_profile(Path(app.config["DATABASE_PATH"]), profile_id)
        except ValueError as exc:
            log_event(logging.WARNING, "profile_manual_refresh_failed", profile_id=profile_id, error=str(exc))
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return jsonify({"error": str(exc), "status": "error"}), 404
            return Response(str(exc), status=404, mimetype="text/plain; charset=utf-8")
        except RuntimeError as exc:
            log_event(logging.WARNING, "profile_manual_refresh_failed", profile_id=profile_id, error=str(exc))
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return jsonify({"error": str(exc), "status": "error"}), 400
            return Response(str(exc), status=400, mimetype="text/plain; charset=utf-8")
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            profile = get_profile_by_id(Path(app.config["DATABASE_PATH"]), profile_id)
            if profile is None:
                log_event(logging.WARNING, "profile_manual_refresh_failed", profile_id=profile_id, error="Profile not found.")
                return jsonify({"error": "Profile not found.", "status": "error"}), 404
            settings = getattr(g, "app_settings", AppSettings())
            return jsonify(
                {
                    "item_count": profile.item_count,
                    "new_items": changes["new_items"],
                    "updated_items": changes["updated_items"],
                    "message": refresh_result_message(changes),
                    "last_refreshed_at": humanize_datetime(profile.last_refreshed_at),
                    "last_refreshed_iso": profile.last_refreshed_at,
                    "next_refresh_iso": get_next_refresh_at(profile).isoformat() if get_next_refresh_at(profile) else "",
                    "next_refresh_at": humanize_next_refresh(profile),
                    "status": profile.last_status,
                    "active": profile.active,
                    "unread_notifications": count_unread_notifications(Path(app.config["DATABASE_PATH"])),
                }
            )
        return redirect(url_for("profile_detail", profile_id=profile_id))

    @app.post("/profiles/<int:profile_id>/allow-links")
    def allow_profile_links_route(profile_id: int) -> Response:
        db_path = Path(app.config["DATABASE_PATH"])
        if get_profile_by_id(db_path, profile_id) is None:
            return Response("Profile not found.", status=404, mimetype="text/plain; charset=utf-8")
        host = request.form.get("host", "")
        if not allow_link_host(db_path, profile_id, host):
            return redirect(url_for("profile_detail", profile_id=profile_id))
        log_event(logging.INFO, "profile_link_host_allowed", profile_id=profile_id, link_host=host)
        try:
            refresh_profile(db_path, profile_id)
        except (ValueError, RuntimeError) as exc:
            log_event(logging.WARNING, "profile_manual_refresh_failed", profile_id=profile_id, error=str(exc))
        return redirect(url_for("profile_detail", profile_id=profile_id, fixed=1))

    @app.post("/profiles/<int:profile_id>/edit")
    def edit_profile_route(profile_id: int) -> Response | tuple[str, int]:
        try:
            profile = get_profile_by_id(Path(app.config["DATABASE_PATH"]), profile_id)
            if profile is None:
                log_event(logging.WARNING, "profile_update_failed", profile_id=profile_id, error="Profile not found.")
                return Response("Profile not found.", status=404, mimetype="text/plain; charset=utf-8")
            config = parse_feed_request(request.form, existing_profile=profile)
            updated_profile = update_profile(Path(app.config["DATABASE_PATH"]), profile_id, config)
            log_event(
                logging.INFO,
                "profile_updated",
                profile_id=updated_profile.id,
                feed_title=updated_profile.feed_title,
                source_host=source_host(updated_profile.source_url),
                fetch_mode=updated_profile.fetch_mode,
            )
            return redirect(url_for("profile_detail", profile_id=profile_id, view="configuration", saved=1))
        except (ValueError, RuntimeError) as exc:
            log_event(logging.WARNING, "profile_update_failed", profile_id=profile_id, error=str(exc))
            profile = get_profile_by_id(Path(app.config["DATABASE_PATH"]), profile_id)
            if profile is None:
                return Response("Profile not found.", status=404, mimetype="text/plain; charset=utf-8")
            return (
                render_detail_page(
                    profile=profile,
                    edit_error=str(exc),
                    edit_form=feed_form_values(request.form),
                ),
                400,
            )

    @app.post("/profiles/<int:profile_id>/delete")
    def delete_profile_route(profile_id: int) -> Response:
        try:
            delete_profile(Path(app.config["DATABASE_PATH"]), profile_id)
        except ValueError as exc:
            log_event(logging.WARNING, "profile_delete_failed", profile_id=profile_id, error=str(exc))
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return jsonify({"error": str(exc)}), 404
            return Response(str(exc), status=404, mimetype="text/plain; charset=utf-8")
        log_event(logging.INFO, "profile_deleted", profile_id=profile_id)
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"deleted": True})
        return redirect(url_for("index"))

    @app.post("/profiles/<int:profile_id>/purge")
    def purge_profile_items_route(profile_id: int) -> Response:
        try:
            purge_feed_items(Path(app.config["DATABASE_PATH"]), profile_id)
        except ValueError as exc:
            log_event(logging.WARNING, "profile_purge_failed", profile_id=profile_id, error=str(exc))
            return Response(str(exc), status=404, mimetype="text/plain; charset=utf-8")
        log_event(logging.INFO, "profile_purged", profile_id=profile_id)
        return redirect(url_for("profile_detail", profile_id=profile_id, purged=1))

    @app.post("/profiles/<int:profile_id>/toggle-active")
    def toggle_profile_active_route(profile_id: int) -> Response:
        profile = get_profile_by_id(Path(app.config["DATABASE_PATH"]), profile_id)
        if profile is None:
            log_event(logging.WARNING, "profile_toggle_failed", profile_id=profile_id, error="Profile not found.")
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return jsonify({"error": "Profile not found."}), 404
            return Response("Profile not found.", status=404, mimetype="text/plain; charset=utf-8")

        toggled = set_profile_active(Path(app.config["DATABASE_PATH"]), profile_id, active=not profile.active)
        log_event(logging.INFO, "profile_toggled", profile_id=profile_id, active=toggled.active, status=toggled.last_status)
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            settings = getattr(g, "app_settings", AppSettings())
            return jsonify(
                {
                    "active": toggled.active,
                    "status": toggled.last_status,
                    "last_refreshed_at": humanize_datetime(toggled.last_refreshed_at),
                    "last_refreshed_iso": toggled.last_refreshed_at,
                    "next_refresh_iso": get_next_refresh_at(toggled).isoformat() if get_next_refresh_at(toggled) else "",
                    "next_refresh_at": humanize_next_refresh(toggled),
                    "unread_notifications": count_unread_notifications(Path(app.config["DATABASE_PATH"])),
                }
            )
        return redirect(url_for("profile_detail", profile_id=profile_id))

    @app.get("/profiles/<int:profile_id>")
    def profile_detail(profile_id: int) -> Response | str:
        profile = get_profile_by_id(Path(app.config["DATABASE_PATH"]), profile_id)
        if profile is None:
            log_event(logging.WARNING, "profile_detail_failed", profile_id=profile_id, error="Profile not found.")
            return Response("Profile not found.", status=404, mimetype="text/plain; charset=utf-8")
        selected_item_id = None
        selected_item_page = None
        if "item" in request.args:
            value = request.args.get("item", "")
            if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2**63:
                return Response("Invalid item ID.", status=400, mimetype="text/plain; charset=utf-8")
            selected_item_id = int(value)
            selected_item_page = feed_item_page(Path(app.config["DATABASE_PATH"]), profile_id, selected_item_id)
            if selected_item_page is None:
                return Response("Item not found in this feed.", status=404, mimetype="text/plain; charset=utf-8")
        edit_form: dict[str, str] = {}
        preview: list[FeedEntry] = []
        preview_error = None
        if request.args.get("preview") == "1":
            edit_form = feed_form_values(request.args)
            edit_form.pop("preview", None)
            try:
                config = parse_feed_request(edit_form, existing_profile=profile)
                preview = extract_feed_entries(config)
            except (ValueError, RuntimeError) as exc:
                preview_error = str(exc)
                log_event(logging.WARNING, "profile_preview_failed", profile_id=profile_id, error=str(exc))
        return render_detail_page(
            profile=profile,
            edit_error=None,
            edit_form=edit_form,
            preview=preview,
            preview_error=preview_error,
            purged=request.args.get("purged") == "1",
            selected_item_id=selected_item_id,
            selected_item_page=selected_item_page,
        )

    def safe_return_destination(value: str | None, profile_id: int | None) -> str:
        fallback = url_for("profile_detail", profile_id=profile_id) if profile_id is not None else url_for("timeline")
        if not value or not value.startswith("/") or value.startswith("//"):
            return fallback
        if "\\" in value or any(ord(char) < 32 for char in value):
            return fallback
        parsed = urlparse(value)
        allowed = parsed.path in {"/", "/feeds", fallback} or (profile_id is None and parsed.path in {"/settings", "/notifications"})
        if profile_id is not None and re.fullmatch(r"/notifications/[1-9]\d*", parsed.path):
            notification = get_notification(Path(app.config["DATABASE_PATH"]), int(parsed.path.rsplit("/", 1)[-1]))
            allowed = notification is not None and notification.profile_id == profile_id
        if parsed.scheme or parsed.netloc or not allowed:
            return fallback
        return value

    @app.get("/safe-browser")
    def safe_browser_route() -> Response:
        return_to = safe_return_destination(request.args.get("return_to"), None)
        safe_session = None
        error = ""
        try:
            safe_session = create_safe_browser_session("")
            safe_session.return_to = return_to
        except RuntimeError as exc:
            error = str(exc)
            log_event(logging.WARNING, "safe_browser_start_failed", error=error)
        return render_safe_browser(None, None, safe_session, return_to, error)

    @app.get("/profiles/<int:profile_id>/items/<int:item_id>/safe")
    def safe_topic_route(profile_id: int, item_id: int) -> Response:
        db_path = Path(app.config["DATABASE_PATH"])
        profile = get_profile_by_id(db_path, profile_id)
        item = get_feed_item(db_path, profile_id, item_id)
        if profile is None or item is None:
            return Response("Topic not found.", status=404, mimetype="text/plain; charset=utf-8")

        if request.method == "GET":
            with closing(connect_db(db_path)) as conn:
                revision = conn.execute("SELECT updated_at FROM feed_items WHERE id = ?", (item.id,)).fetchone()[0]
            mark_topics_seen(db_path, [item.id], {str(item.id): revision or ""})

        return_to = safe_return_destination(request.args.get("return_to"), profile_id)
        error = ""
        safe_session = None
        try:
            safe_session = create_safe_browser_session(item.link, profile_id, item_id)
            safe_session.return_to = return_to
        except RuntimeError as exc:
            error = str(exc)
            log_event(
                logging.WARNING,
                "safe_browser_start_failed",
                profile_id=profile_id,
                item_id=item_id,
                source_host=source_host(item.link),
                error=error,
            )

        return render_safe_browser(profile, item, safe_session, return_to, error)

    def render_safe_browser(profile, item, safe_session, return_to, error) -> Response:
        response = Response(
            render_template(
                "safe_browser.html",
                profile=profile,
                item=item,
                safe_session=safe_session,
                return_to=return_to,
                error=error,
            ),
            status=503 if error else 200,
            mimetype="text/html",
        )
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-src 'none'; "
            "object-src 'none'; base-uri 'none'; form-action 'self'"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def require_safe_session(profile_id: int | None, item_id: int | None, session_id: str) -> SafeBrowserSession | None:
        return get_safe_browser_session(session_id, profile_id, item_id)

    @app.get("/safe-browser/<session_id>/screenshot", defaults={"profile_id": None, "item_id": None})
    @app.get("/profiles/<int:profile_id>/items/<int:item_id>/safe/<session_id>/screenshot")
    def safe_browser_screenshot_route(profile_id: int | None, item_id: int | None, session_id: str) -> Response:
        safe_session = require_safe_session(profile_id, item_id, session_id)
        if safe_session is None:
            return Response("Safe browser session expired.", status=410, mimetype="text/plain; charset=utf-8")
        try:
            screenshot = safe_session.execute("screenshot")
        except RuntimeError as exc:
            status = 410 if safe_session.closed else 503
            log_event(logging.WARNING, "safe_browser_read_failed", action="screenshot",
                      session_closed=safe_session.closed, error=str(exc).split("\n", 1)[0])
            return Response(str(exc), status=status, mimetype="text/plain; charset=utf-8",
                            headers={"Retry-After": "1"} if status == 503 else {})
        frame_tag = hashlib.sha256(screenshot).hexdigest()
        if request.if_none_match.contains(frame_tag):
            response = Response(status=304)
        else:
            response = Response(screenshot, mimetype="image/jpeg")
        response.set_etag(frame_tag)
        response.headers["Cache-Control"] = "private, no-cache"
        return response

    def safe_state_with_downloaders(state: dict[str, Any]) -> dict[str, Any]:
        visible_downloads = []
        for downloaded in state.get("downloads", []):
            downloaded["downloaders"] = eligible_profiles(Path(app.config["DATABASE_PATH"]), downloaded["name"], downloaded.get("kind", "file"))
            if downloaded.get("kind") != "magnet" or downloaded["downloaders"]:
                visible_downloads.append(downloaded)
        if "downloads" in state:
            state["downloads"] = visible_downloads
        return state

    @app.get("/safe-browser/<session_id>/state", defaults={"profile_id": None, "item_id": None})
    @app.get("/profiles/<int:profile_id>/items/<int:item_id>/safe/<session_id>/state")
    def safe_browser_state_route(profile_id: int | None, item_id: int | None, session_id: str) -> Response:
        safe_session = require_safe_session(profile_id, item_id, session_id)
        if safe_session is None:
            return jsonify({"error": "Safe browser session expired."}), 410
        try:
            state = safe_session.execute("state")
            return jsonify(safe_state_with_downloaders(state))
        except RuntimeError as exc:
            status = 410 if safe_session.closed else 503
            log_event(logging.WARNING, "safe_browser_read_failed", action="state",
                      session_closed=safe_session.closed, error=str(exc).split("\n", 1)[0])
            return jsonify({"error": str(exc)}), status, {"Retry-After": "1"} if status == 503 else {}

    @app.get("/safe-browser/<session_id>/stream", defaults={"profile_id": None, "item_id": None})
    @app.get("/profiles/<int:profile_id>/items/<int:item_id>/safe/<session_id>/stream")
    def safe_browser_stream_route(profile_id: int | None, item_id: int | None, session_id: str) -> Response:
        safe_session = require_safe_session(profile_id, item_id, session_id)
        if safe_session is None:
            return Response("Safe browser session expired.", status=410, mimetype="text/plain; charset=utf-8")
        with _safe_browser_sessions_lock:
            watched = sum(other.live.viewer is not None for other in _safe_browser_sessions.values() if other is not safe_session)
        if watched >= SAFE_BROWSER_MAX_LIVE_VIEWS:
            return Response("Too many live views are open.", status=503, mimetype="text/plain; charset=utf-8")
        response = Response(safe_session.live.watch(), mimetype="application/octet-stream")
        response.headers["X-Accel-Buffering"] = "no"  # Nginx would otherwise collect pictures before passing them on.
        return response

    @app.post("/safe-browser/<session_id>/command", defaults={"profile_id": None, "item_id": None})
    @app.post("/profiles/<int:profile_id>/items/<int:item_id>/safe/<session_id>/command")
    def safe_browser_command_route(profile_id: int | None, item_id: int | None, session_id: str) -> Response:
        safe_session = require_safe_session(profile_id, item_id, session_id)
        if safe_session is None:
            return jsonify({"error": "Safe browser session expired."}), 410
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Browser command must be a JSON object."}), 400
        action = str(payload.pop("action", ""))
        if action == "shown":
            number = payload.get("number")
            if not isinstance(number, int):
                return jsonify({"error": "A picture number is required."}), 400
            safe_session.live.shown(number)
            return Response(status=204)
        if action not in {"click", "contextmenu", "scroll", "key", "text", "edit", "back", "forward", "reload", "navigate", "viewport"}:
            return jsonify({"error": "Unsupported browser action."}), 400
        try:
            return jsonify(safe_state_with_downloaders(safe_session.execute(action, **payload)))
        except (RuntimeError, ValueError) as exc:
            log_event(logging.WARNING, "safe_browser_command_failed", action=action,
                      session_closed=safe_session.closed, error=str(exc).split("\n", 1)[0])
            return jsonify({"error": str(exc)}), 410 if safe_session.closed else 400

    @app.get("/safe-browser/<session_id>/downloads/<download_id>", defaults={"profile_id": None, "item_id": None})
    @app.get("/profiles/<int:profile_id>/items/<int:item_id>/safe/<session_id>/downloads/<download_id>")
    def safe_browser_download_route(
        profile_id: int | None,
        item_id: int | None,
        session_id: str,
        download_id: str,
    ) -> Response:
        safe_session = require_safe_session(profile_id, item_id, session_id)
        if safe_session is None:
            return Response("Safe browser session expired.", status=410, mimetype="text/plain; charset=utf-8")
        try:
            download = safe_session.execute("download", download_id=download_id)
        except RuntimeError as exc:
            return Response(str(exc), status=404, mimetype="text/plain; charset=utf-8")
        return send_file(
            download["path"],
            as_attachment=True,
            download_name=download["name"],
            max_age=0,
        )

    @app.post("/safe-browser/<session_id>/close", defaults={"profile_id": None, "item_id": None})
    @app.post("/profiles/<int:profile_id>/items/<int:item_id>/safe/<session_id>/close")
    def safe_browser_close_route(profile_id: int | None, item_id: int | None, session_id: str) -> Response:
        safe_session = require_safe_session(profile_id, item_id, session_id)
        return_to = safe_return_destination(
            getattr(safe_session, "return_to", None) or request.form.get("return_to"), profile_id
        )
        if safe_session is not None:
            safe_session.stop()
        return redirect(return_to)

    @app.post("/profiles/<int:profile_id>/preview")
    def profile_preview_route(profile_id: int) -> Response:
        profile = get_profile_by_id(Path(app.config["DATABASE_PATH"]), profile_id)
        if profile is None:
            log_event(logging.WARNING, "preview_failed", preview_scope="profile", profile_id=profile_id, error="Profile not found.")
            return jsonify({"items": [], "error": "Profile not found."}), 404
        try:
            config = parse_feed_request(request.form, existing_profile=profile)
            preview = extract_feed_entries(config)
            log_event(
                logging.INFO,
                "preview_completed",
                preview_scope="profile",
                profile_id=profile_id,
                source_host=source_host(config.source_url),
                fetch_mode=config.fetch_mode,
                entry_count=len(preview),
            )
            return jsonify({"items": serialize_preview(preview), "error": None})
        except (ValueError, RuntimeError) as exc:
            log_event(logging.WARNING, "preview_failed", preview_scope="profile", profile_id=profile_id, error=str(exc))
            return jsonify({"items": [], "error": str(exc)}), 400

    @app.get("/profiles/<int:profile_id>/preview/stream")
    def profile_preview_stream_route(profile_id: int) -> Response:
        profile = get_profile_by_id(Path(app.config["DATABASE_PATH"]), profile_id)
        if profile is None:
            log_event(logging.WARNING, "preview_stream_request_invalid", preview_scope="profile", profile_id=profile_id, error="Profile not found.")
            return Response(
                sse_event("error", {"error": "Profile not found."}) + sse_event("done", {}),
                mimetype="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                },
            )
        try:
            config = parse_feed_request(request.args, existing_profile=profile)
        except (ValueError, RuntimeError) as exc:
            log_event(logging.WARNING, "preview_stream_request_invalid", preview_scope="profile", profile_id=profile_id, error=str(exc))
            return Response(
                sse_event("error", {"error": str(exc)}) + sse_event("done", {}),
                mimetype="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                },
            )
        return stream_preview_response(config)

    @app.get("/feeds/<token>.xml")
    def feed_route(token: str) -> Response:
        token_hash = token_fingerprint(token)
        log_event(logging.INFO, "feed_requested", token_hash=token_hash, response_format="xml")
        profile, entries = load_feed_payload(Path(app.config["DATABASE_PATH"]), token)
        if profile is None:
            log_event(logging.WARNING, "feed_request_failed", token_hash=token_hash, response_format="xml", error="Feed not found.")
            return Response("Feed not found.", status=404, mimetype="text/plain; charset=utf-8")
        if not profile.active:
            log_event(
                logging.WARNING,
                "feed_request_failed",
                token_hash=token_hash,
                profile_id=profile.id,
                response_format="xml",
                error="Feed not found.",
            )
            return Response("Feed not found.", status=404, mimetype="text/plain; charset=utf-8")
        xml_payload = render_rss(profile.to_feed_request(), entries)
        log_event(
            logging.INFO,
            "feed_served",
            token_hash=token_hash,
            profile_id=profile.id,
            response_format="xml",
            item_count=len(entries),
        )
        return Response(xml_payload, mimetype="application/rss+xml; charset=utf-8")

    @app.get("/feeds/<token>/view")
    def feed_view_route(token: str) -> Response | str:
        token_hash = token_fingerprint(token)
        log_event(logging.INFO, "feed_requested", token_hash=token_hash, response_format="html")
        profile, entries = load_feed_payload(Path(app.config["DATABASE_PATH"]), token)
        if profile is None:
            log_event(logging.WARNING, "feed_request_failed", token_hash=token_hash, response_format="html", error="Feed not found.")
            return Response("Feed not found.", status=404, mimetype="text/plain; charset=utf-8")
        if not profile.active:
            log_event(
                logging.WARNING,
                "feed_request_failed",
                token_hash=token_hash,
                profile_id=profile.id,
                response_format="html",
                error="Feed not found.",
            )
            return Response("Feed not found.", status=404, mimetype="text/plain; charset=utf-8")
        xml_payload = render_rss(profile.to_feed_request(), entries)
        log_event(
            logging.INFO,
            "feed_served",
            token_hash=token_hash,
            profile_id=profile.id,
            response_format="html",
            item_count=len(entries),
        )
        return render_template(
            "xml_view.html",
            profile=profile,
            feed_url=build_feed_url(request.url_root, profile.feed_token, getattr(g, "app_settings", AppSettings()).public_base_url),
            xml_payload=highlight_xml(format_xml(xml_payload)),
        )

    return app


def ensure_scheduler(app: Flask) -> None:
    global _scheduler_started
    with _scheduler_lock:
        if _scheduler_started:
            return

        stop_event = Event()
        app.config["SCHEDULER_STOP_EVENT"] = stop_event
        thread = Thread(
            target=run_scheduler_loop,
            args=(Path(app.config["DATABASE_PATH"]), stop_event),
            daemon=True,
            name="rss-site-bridge-scheduler",
        )
        thread.start()
        app.config["SCHEDULER_THREAD"] = thread
        _scheduler_started = True
        log_event(
            logging.INFO,
            "scheduler_started",
            database_path=Path(app.config["DATABASE_PATH"]),
            interval_seconds=SCHEDULER_INTERVAL_SECONDS,
            thread_name=thread.name,
        )


def run_scheduler_loop(db_path: Path, stop_event: Event) -> None:
    while not stop_event.is_set():
        try:
            refresh_due_profiles(db_path)
            from .tasks import dispatch as dispatch_tasks
            dispatch_tasks(db_path)
        except Exception as exc:
            log_event(
                logging.ERROR,
                "scheduler_sweep_failed",
                exc_info=(type(exc), exc, exc.__traceback__),
                database_path=db_path,
                error=str(exc),
            )
        stop_event.wait(SCHEDULER_INTERVAL_SECONDS)


def load_form() -> dict[str, str]:
    return {
        "feed_title": "",
        "source_url": "",
        "item_selector": "",
        "title_selector": "",
        "link_selector": "",
        "summary_selector": "",
        "filter_rules": "",
        "exclude_filter_rules": "",
        "max_items": "25",
        "refresh_interval_minutes": "60",
        "cron_expression": "",
        "schedule_timezone": "UTC",
        "priority": "0",
        "fetch_mode": "http",
        "notify_on_success": "",
        "notify_on_failure": "1",
        "notify_failure_categories": ",".join(FAILURE_NOTIFICATION_CATEGORIES),
    }


SCHEDULE_CHOICES = ((30, "Every 30 minutes"), (60, "Every hour"), (180, "Every 3 hours"), (360, "Every 6 hours"), (720, "Every 12 hours"), (1440, "Once a day"))


def feed_form_values(values: Any) -> dict[str, str]:
    """Retain repeated notification choices and explicit unchecked values on errors."""
    result = values.to_dict()
    if "notify_failure_categories_present" in values:
        result["notify_failure_categories"] = ",".join(values.getlist("notify_failure_categories"))
        result["notify_on_success"] = values.get("notify_on_success", "")
    return result


def build_clone_title(db_path: Path, original_title: str) -> str:
    existing_titles = {profile.feed_title.casefold() for profile in list_profiles(db_path)}
    match = re.fullmatch(r"(?P<base>.*?)(?: copy(?: (?P<suffix>\d+))?)?", original_title.strip(), re.IGNORECASE)
    base_name = match.group("base").strip() if match else original_title.strip()
    base_title = f"{base_name} copy"
    if base_title.casefold() not in existing_titles:
        return base_title

    suffix = 1
    current_suffix_match = re.fullmatch(rf"{re.escape(base_title)} (?P<suffix>\d+)", original_title.strip(), re.IGNORECASE)
    if current_suffix_match:
        suffix = int(current_suffix_match.group("suffix")) + 1
    while True:
        candidate = f"{base_title} {suffix}"
        if candidate.casefold() not in existing_titles:
            return candidate
        suffix += 1


def parse_request_values(values: Any, existing_profile: StoredProfile | None = None) -> FeedRequest:
    source_url = normalize_source_url(values.get("source_url", ""))
    fetch_mode = values.get("fetch_mode", "http").strip() or "http"
    if fetch_mode not in {"http", "browser"}:
        raise ValueError("Fetch mode must be http or browser.")
    notify_on_success = (
        parse_checkbox(values.get("notify_on_success"))
        if "notify_on_success" in values or "notify_failure_categories_present" in values
        else (existing_profile.notify_on_success if existing_profile is not None else False)
    )
    notify_on_failure = (
        parse_checkbox(values.get("notify_on_failure"))
        if "notify_on_failure" in values
        else (existing_profile.notify_on_failure if existing_profile is not None else True)
    )
    notify_failure_categories = parse_notification_categories_from_values(values, existing_profile, notify_on_failure)

    return FeedRequest(
        feed_title=require_text(values.get("feed_title", ""), "Feed title"),
        source_url=source_url,
        item_selector=require_text(values.get("item_selector", ""), "Item selector"),
        title_selector=require_text(values.get("title_selector", ""), "Title selector"),
        link_selector=require_text(values.get("link_selector", ""), "Link selector"),
        summary_selector=values.get("summary_selector", "").strip(),
        filter_rules=normalize_filter_rules(values.get("filter_rules", "")),
        exclude_filter_rules=normalize_filter_rules(values.get("exclude_filter_rules", "")),
        max_items=parse_max_items(values.get("max_items", "25")),
        refresh_interval_minutes=parse_refresh_interval(values.get("refresh_interval_minutes", "60")),
        cron_expression=validate_cron(values.get("cron_expression", "")),
        schedule_timezone=parse_timezone_name(values.get("schedule_timezone", "UTC")),
        priority=parse_priority(values.get("priority", "0")),
        fetch_mode=fetch_mode,
        notify_on_success=notify_on_success,
        notify_on_failure=bool(notify_failure_categories),
        notify_failure_categories=notify_failure_categories,
        # The approval belongs to one source site, so moving the feed elsewhere drops it.
        allowed_link_host=existing_profile.allowed_link_host
        if existing_profile is not None and source_host(existing_profile.source_url) == source_host(source_url) else "",
    )


def parse_notification_categories_from_values(
    values: Any,
    existing_profile: StoredProfile | None,
    notify_on_failure: bool,
) -> tuple[str, ...]:
    raw_categories: list[str]
    if hasattr(values, "getlist"):
        raw_categories = [str(value) for value in values.getlist("notify_failure_categories")]
    else:
        raw_value = values.get("notify_failure_categories", None) if hasattr(values, "get") else None
        if raw_value is None:
            raw_categories = []
        elif isinstance(raw_value, (list, tuple)):
            raw_categories = [str(value) for value in raw_value]
        else:
            raw_categories = [part.strip() for part in str(raw_value).split(",")]

    selected = normalize_failure_categories(raw_categories)
    if selected:
        return selected
    if raw_categories or "notify_failure_categories" in values or "notify_failure_categories_present" in values:
        return ()
    if existing_profile is not None:
        return existing_profile.notify_failure_categories
    return FAILURE_NOTIFICATION_CATEGORIES if notify_on_failure else ()


def normalize_failure_categories(values: Iterable[str]) -> tuple[str, ...]:
    selected: list[str] = []
    for value in values:
        normalized = str(value).strip()
        if normalized in FAILURE_NOTIFICATION_CATEGORIES and normalized not in selected:
            selected.append(normalized)
    return tuple(selected)


def normalize_source_url(source_url: str) -> str:
    source_url = source_url.strip()
    parsed = urlparse(source_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Source URL must be a full http or https URL.")
    return source_url


def require_text(value: str, label: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError(f"{label} is required.")
    return value


def parse_max_items(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError("Max items must be a number.") from exc
    if value < 1 or value > 100:
        raise ValueError("Max items must be between 1 and 100.")
    return value


def parse_refresh_interval(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError("Refresh interval must be a number of minutes.") from exc
    if value < 0 or value > 1440:
        raise ValueError("Refresh interval must be between 0 and 1440 minutes.")
    return value


def normalize_filter_rules(raw: str) -> str:
    lines = [line.strip() for line in raw.splitlines()]
    return "\n".join(line for line in lines if line)


def pick_selected_profile(profiles: list[StoredProfile], selected_profile_id: int | None) -> StoredProfile | None:
    if not profiles:
        return None
    if selected_profile_id is None:
        return profiles[0]
    for profile in profiles:
        if profile.id == selected_profile_id:
            return profile
    return profiles[0]


def emit_progress(progress: Callable[[str, str], None] | None, title: str, detail: str) -> None:
    if progress is not None:
        progress(title, detail)


def extract_feed_entries(
    config: FeedRequest,
    *,
    progress: Callable[[str, str], None] | None = None,
    document: FetchedDocument | None = None,
    soup: Any = None,
) -> list[FeedEntry]:
    """Read the items on a page. Pass ``soup`` with ``document`` to reuse a page that is already parsed."""
    try:
        from bs4 import BeautifulSoup
    except ModuleNotFoundError as exc:
        raise RuntimeError("beautifulsoup4 is required to extract topics from HTML.") from exc

    log_event(
        logging.INFO,
        "entry_extraction_started",
        source_host=source_host(config.source_url),
        fetch_mode=config.fetch_mode,
        max_items=config.max_items,
        include_filter_count=len(parse_filter_rule_lines(config.filter_rules)),
        exclude_filter_count=len(parse_filter_rule_lines(config.exclude_filter_rules)),
    )
    emit_progress(progress, "Accessing website", "Opening the source page.")
    fetched_document = document if document is not None else fetch_html(config.source_url, config.fetch_mode, progress=progress)
    if isinstance(fetched_document, FetchedDocument):
        html = fetched_document.html
        if fetched_document.final_url != config.source_url:
            config.source_url = fetched_document.final_url
            emit_progress(progress, "Following redirect", f"Resolved to {config.source_url}.")
    else:
        html = fetched_document
    emit_progress(progress, "Analyzing document", "Parsing the returned HTML.")
    if soup is None:
        soup = BeautifulSoup(html, "html.parser")
    emit_progress(progress, "Matching selectors", "Locating item nodes from the page.")
    nodes = soup.select(config.item_selector)
    if not nodes:
        log_event(
            logging.WARNING,
            "entry_extraction_failed",
            source_host=source_host(config.source_url),
            fetch_mode=config.fetch_mode,
            error="No topic nodes matched the item selector.",
        )
        raise ValueError("No topic nodes matched the item selector.")
    emit_progress(progress, "Matching selectors", f"Matched {len(nodes)} item nodes.")

    parsed_filter_rules = parse_filter_rules(config.filter_rules)
    parsed_exclude_filter_rules = parse_filter_rules(config.exclude_filter_rules)
    now = datetime.now(timezone.utc)
    emit_progress(progress, "Extracting entries", "Reading titles and links from matched nodes.")
    container_fallback_used = False
    extraction_diagnostics: dict[str, Any] = {"has_usable_entries": False, "blocked_link_error": None, "blocked_hosts": {}}
    entries = extract_entries_from_item_nodes(
        nodes,
        config,
        now,
        progress=progress,
        parsed_filter_rules=parsed_filter_rules,
        parsed_exclude_filter_rules=parsed_exclude_filter_rules,
        diagnostics=extraction_diagnostics,
    )
    if should_use_container_link_fallback(nodes, entries, config):
        emit_progress(progress, "Expanding repeated links", "Detected grouped links inside a container. Expanding them.")
        container_entries = extract_entries_from_link_collections(
            nodes,
            config,
            now,
            progress=progress,
            parsed_filter_rules=parsed_filter_rules,
            parsed_exclude_filter_rules=parsed_exclude_filter_rules,
            diagnostics=extraction_diagnostics,
        )
        if len(container_entries) >= len(entries):
            entries = container_entries
            container_fallback_used = True

    if not extraction_diagnostics["has_usable_entries"]:
        blocked_link_error = extraction_diagnostics["blocked_link_error"]
        log_event(
            logging.WARNING,
            "entry_extraction_failed",
            source_host=source_host(config.source_url),
            fetch_mode=config.fetch_mode,
            matched_node_count=len(nodes),
            error=str(blocked_link_error or "Matched nodes did not contain usable titles and links."),
        )
        if blocked_link_error is not None:
            hosts = extraction_diagnostics["blocked_hosts"]
            blocked_link_error.host = max(hosts, key=hosts.get) if hosts else ""
            raise blocked_link_error
        raise ValueError("Matched nodes did not contain usable titles and links.")
    filtered_entries = apply_entry_filters(entries, parsed_filter_rules, parsed_exclude_filter_rules)[: config.max_items]
    emit_progress(progress, "Applying filters", "Evaluating filter rules against extracted titles." if filtered_entries
                  else "Usable topics were found, but none matched the include/exclude filters.")
    emit_progress(progress, "Preparing preview", "Formatting extracted titles and links.")
    log_event(
        logging.INFO,
        "entry_extraction_completed",
        source_host=source_host(config.source_url),
        fetch_mode=config.fetch_mode,
        matched_node_count=len(nodes),
        extracted_entry_count=len(entries),
        returned_entry_count=len(filtered_entries),
        include_filter_count=len(parsed_filter_rules),
        exclude_filter_count=len(parsed_exclude_filter_rules),
        container_fallback_used=container_fallback_used,
        has_usable_entries=extraction_diagnostics["has_usable_entries"],
    )
    return filtered_entries


def select_node_with_scope(node: Any, selector: str) -> Any:
    matches = select_nodes_with_scope(node, selector)
    return matches[0] if matches else None


def select_nodes_with_scope(node: Any, selector: str) -> list[Any]:
    matches = [node]
    for step in (part.strip() for part in selector.split(">>")):
        found = []
        for match in matches:
            if step in {":scope", "self"}:
                found.append(match)
            elif step == "parent":
                if match.parent is not None:
                    found.append(match.parent)
            else:
                found.extend(match.select(step))
        seen = set()
        matches = []
        for match in found:
            if id(match) not in seen:
                seen.add(id(match))
                matches.append(match)
    return matches


def extract_entries_from_item_nodes(
    nodes: list[Any],
    config: FeedRequest,
    now: datetime,
    *,
    progress: Callable[[str, str], None] | None = None,
    parsed_filter_rules: list[Any] | None = None,
    parsed_exclude_filter_rules: list[Any] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> list[FeedEntry]:
    entries: list[FeedEntry] = []
    total = len(nodes)
    parsed_filter_rules = parsed_filter_rules or []
    parsed_exclude_filter_rules = parsed_exclude_filter_rules or []
    for index, node in enumerate(nodes, start=1):
        if index == 1 or index % 25 == 0 or index == total:
            emit_progress(progress, "Extracting entries", f"Processed {index} of {total} matched nodes.")
        try:
            entry = build_entry_from_nodes(
                container_node=node,
                title_node=select_node_with_scope(node, config.title_selector),
                link_node=select_node_with_scope(node, config.link_selector),
                config=config,
                now=now,
            )
        except BlockedTopicLinkError as exc:
            if diagnostics is not None:
                record_blocked_link(diagnostics, exc)
            continue
        if entry is None:
            continue
        if diagnostics is not None:
            diagnostics["has_usable_entries"] = True
        if parsed_filter_rules and not entry_matches_any_filter_rule(entry, parsed_filter_rules):
            continue
        if parsed_exclude_filter_rules and entry_matches_any_filter_rule(entry, parsed_exclude_filter_rules):
            continue
        entries.append(entry)
        if len(entries) >= config.max_items:
            break
    return entries


def should_use_container_link_fallback(nodes: list[Any], entries: list[FeedEntry], config: FeedRequest) -> bool:
    for node in nodes:
        if len(select_nodes_with_scope(node, config.link_selector)) > 1:
            return True
    return False


def extract_entries_from_link_collections(
    nodes: list[Any],
    config: FeedRequest,
    now: datetime,
    *,
    progress: Callable[[str, str], None] | None = None,
    parsed_filter_rules: list[Any] | None = None,
    parsed_exclude_filter_rules: list[Any] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> list[FeedEntry]:
    entries: list[FeedEntry] = []
    seen_links: set[str] = set()
    parsed_filter_rules = parsed_filter_rules or []
    parsed_exclude_filter_rules = parsed_exclude_filter_rules or []
    link_groups = [select_nodes_with_scope(node, config.link_selector) for node in nodes]
    total_links = sum(len(link_nodes) for link_nodes in link_groups)
    processed_links = 0
    for node, link_nodes in zip(nodes, link_groups):
        for link_node in link_nodes:
            processed_links += 1
            title_node = resolve_repeated_link_title_node(link_node, config)
            title_text = extract_repeated_link_title_text(node, link_node, title_node, config)
            try:
                entry = build_entry_from_nodes(
                    container_node=node,
                    title_node=title_node,
                    link_node=link_node,
                    title_text=title_text,
                    config=config,
                    now=now,
                )
            except BlockedTopicLinkError as exc:
                if diagnostics is not None:
                    record_blocked_link(diagnostics, exc)
                continue
            if entry is None or entry.link in seen_links:
                continue
            if diagnostics is not None:
                diagnostics["has_usable_entries"] = True
            if parsed_filter_rules and not entry_matches_any_filter_rule(entry, parsed_filter_rules):
                continue
            if parsed_exclude_filter_rules and entry_matches_any_filter_rule(entry, parsed_exclude_filter_rules):
                continue
            seen_links.add(entry.link)
            entries.append(entry)
            if processed_links == 1 or processed_links % 25 == 0 or processed_links == total_links:
                emit_progress(
                    progress,
                    "Expanding repeated links",
                    f"Processed {processed_links} of {total_links} linked topics.",
                )
            if len(entries) >= config.max_items:
                return entries
    return entries


def parse_filter_rule_lines(filter_rules: str) -> list[str]:
    return [line.strip() for line in filter_rules.splitlines() if line.strip()]


def parse_filter_rules(filter_rules: str) -> list[Any]:
    return [parse_filter_expression(rule) for rule in parse_filter_rule_lines(filter_rules)]


def entry_matches_filter_term(entry: FeedEntry, term: str) -> bool:
    title = entry.title.casefold()
    normalized_term = term.casefold()
    if "*" in normalized_term or "?" in normalized_term:
        pattern = normalized_term
        if not pattern.startswith("*"):
            pattern = f"*{pattern}"
        if not pattern.endswith("*"):
            pattern = f"{pattern}*"
        return fnmatchcase(title, pattern)
    return normalized_term in title


def parse_filter_expression(expression: str) -> Any:
    normalized_expression = expression.strip()
    if not normalized_expression:
        raise ValueError("Filter expressions cannot be empty.")
    if not re.search(r"\b(?:AND|OR)\b|[()]", normalized_expression, re.IGNORECASE):
        return ("TERM", normalized_expression)

    tokens = tokenize_filter_expression(normalized_expression)
    position = 0

    def current() -> tuple[str, str] | None:
        if position >= len(tokens):
            return None
        return tokens[position]

    def consume(expected_type: str | None = None) -> tuple[str, str]:
        nonlocal position
        token = current()
        if token is None:
            raise ValueError("Incomplete filter expression.")
        if expected_type is not None and token[0] != expected_type:
            raise ValueError(f"Expected {expected_type.lower()} in filter expression.")
        position += 1
        return token

    def parse_or_expression() -> Any:
        node = parse_and_expression()
        while current() is not None and current()[0] == "OR":
            consume("OR")
            node = ("OR", node, parse_and_expression())
        return node

    def parse_and_expression() -> Any:
        node = parse_primary()
        while current() is not None and current()[0] == "AND":
            consume("AND")
            node = ("AND", node, parse_primary())
        return node

    def parse_primary() -> Any:
        token = current()
        if token is None:
            raise ValueError("Incomplete filter expression.")
        if token[0] == "TERM":
            return ("TERM", consume("TERM")[1])
        if token[0] == "LPAREN":
            consume("LPAREN")
            node = parse_or_expression()
            consume("RPAREN")
            return node
        raise ValueError("Expected a filter term or parenthesized group.")

    tree = parse_or_expression()
    if current() is not None:
        raise ValueError("Unexpected token in filter expression.")
    return tree


def tokenize_filter_expression(expression: str) -> list[tuple[str, str]]:
    token_pattern = re.compile(
        r"""
        \s*
        (?:
            (?P<LPAREN>\() |
            (?P<RPAREN>\)) |
            (?P<QUOTED>"[^"]*"|'[^']*') |
            (?P<OP>\bAND\b|\bOR\b) |
            (?P<TERM>[^()\s]+)
        )
        """,
        re.IGNORECASE | re.VERBOSE,
    )

    tokens: list[tuple[str, str]] = []
    position = 0
    while position < len(expression):
        match = token_pattern.match(expression, position)
        if match is None:
            raise ValueError("Invalid filter expression.")
        position = match.end()
        if match.lastgroup == "LPAREN":
            tokens.append(("LPAREN", "("))
        elif match.lastgroup == "RPAREN":
            tokens.append(("RPAREN", ")"))
        elif match.lastgroup == "QUOTED":
            tokens.append(("TERM", match.group(match.lastgroup)[1:-1]))
        elif match.lastgroup == "OP":
            tokens.append((match.group(match.lastgroup).upper(), match.group(match.lastgroup).upper()))
        elif match.lastgroup == "TERM":
            tokens.append(("TERM", match.group(match.lastgroup)))
    return tokens


def evaluate_filter_expression(tree: Any, entry: FeedEntry) -> bool:
    node_type = tree[0]
    if node_type == "TERM":
        return entry_matches_filter_term(entry, tree[1])
    if node_type == "AND":
        return evaluate_filter_expression(tree[1], entry) and evaluate_filter_expression(tree[2], entry)
    if node_type == "OR":
        return evaluate_filter_expression(tree[1], entry) or evaluate_filter_expression(tree[2], entry)
    raise ValueError("Unsupported filter expression node.")


def entry_matches_any_filter_rule(entry: FeedEntry, parsed_rules: list[Any]) -> bool:
    return any(evaluate_filter_expression(rule, entry) for rule in parsed_rules)


def apply_entry_filters(
    entries: list[FeedEntry],
    include_rules: list[Any],
    exclude_rules: list[Any],
) -> list[FeedEntry]:
    if not include_rules and not exclude_rules:
        return entries
    return [
        entry
        for entry in entries
        if (not include_rules or entry_matches_any_filter_rule(entry, include_rules))
        and (not exclude_rules or not entry_matches_any_filter_rule(entry, exclude_rules))
    ]


def resolve_repeated_link_title_node(link_node: Any, config: FeedRequest) -> Any:
    normalized_title_selector = config.title_selector.strip()
    normalized_link_selector = config.link_selector.strip()
    if normalized_title_selector in {":scope", "self"}:
        return link_node
    if normalized_title_selector == normalized_link_selector:
        return link_node
    title_node = select_node_with_scope(link_node, config.title_selector)
    if title_node is not None:
        return title_node
    return link_node


def extract_repeated_link_title_text(
    container_node: Any,
    link_node: Any,
    title_node: Any,
    config: FeedRequest,
) -> str | None:
    normalized_title_selector = config.title_selector.strip()
    normalized_link_selector = config.link_selector.strip()
    if normalized_title_selector not in {normalized_link_selector, ":scope", "self"}:
        return None

    if title_node is not None and title_node is not link_node:
        title_text = title_node.get_text(" ", strip=True)
        if title_text:
            return title_text

    contextual_title = extract_inline_title_text(container_node, link_node)
    if contextual_title:
        return contextual_title
    return None


def extract_inline_title_text(container_node: Any, link_node: Any) -> str:
    # Read the visual line around this anchor, treating wrappers as transparent.
    # Never cross another link, a line break, or a block boundary.
    tokens: list[tuple[str, Any, str]] = []
    blocks = {"p", "div", "li", "article", "section", "tr", "td", "h1", "h2", "h3", "h4", "h5", "h6"}

    def walk(node: Any) -> None:
        name = getattr(node, "name", None)
        if name in {"script", "style"}:
            return
        if name == "a":
            tokens.append(("link", node, node.get_text(" ", strip=True)))
            return
        if name == "br":
            tokens.append(("boundary", None, ""))
            return
        if name is None:
            if type(node).__name__ != "Comment":
                tokens.append(("text", None, str(node)))
            return
        if name in blocks:
            tokens.append(("boundary", None, ""))
        for child in node.contents:
            walk(child)
        if name in blocks:
            tokens.append(("boundary", None, ""))

    walk(container_node)
    index = next((i for i, token in enumerate(tokens) if token[1] is link_node), None)
    anchor_text = link_node.get_text(" ", strip=True)
    if index is None:
        return anchor_text
    start = index
    while start > 0 and tokens[start - 1][0] == "text":
        start -= 1
    end = index + 1
    while end < len(tokens) and tokens[end][0] == "text":
        end += 1
    return " ".join(" ".join(token[2] for token in tokens[start:end]).split()) or anchor_text


def build_entry_from_nodes(
    *,
    container_node: Any,
    title_node: Any,
    link_node: Any,
    title_text: str | None = None,
    config: FeedRequest,
    now: datetime,
) -> FeedEntry | None:
    if title_node is None or link_node is None:
        return None

    href = link_node.get("href")
    if not href:
        return None

    absolute_link = normalize_topic_link(config.source_url, href, config.allowed_link_host)
    title = title_text or title_node.get_text(" ", strip=True)
    if not title:
        return None

    summary = ""
    if config.summary_selector:
        summary_node = select_node_with_scope(container_node, config.summary_selector)
        if summary_node is not None:
            summary = summary_node.get_text(" ", strip=True)

    return FeedEntry(
        title=title,
        link=absolute_link,
        summary=summary,
        published_at=now,
    )


class BlockedTopicLinkError(ValueError):
    """A single link is not allowed in the feed; other links on the page may still be."""

    def __init__(self, message: str, host: str = "") -> None:
        super().__init__(message)
        self.host = host


def record_blocked_link(diagnostics: dict[str, Any], error: BlockedTopicLinkError) -> None:
    diagnostics["blocked_link_error"] = error
    if error.host:
        diagnostics["blocked_hosts"][error.host] = diagnostics["blocked_hosts"].get(error.host, 0) + 1


def normalize_topic_link(source_url: str, href: str, allowed_host: str = "") -> str:
    joined = urljoin(source_url, href)
    parsed_source = urlparse(source_url)
    parsed_joined = urlparse(joined)

    if parsed_joined.scheme not in {"http", "https"}:
        raise BlockedTopicLinkError("Topic links must resolve to http or https URLs.")
    if parsed_joined.netloc != parsed_source.netloc and (not allowed_host or parsed_joined.netloc != allowed_host):
        # A name with sign-in details in it is never offered for approval.
        raise BlockedTopicLinkError("Off-site topic links are blocked by default.", "" if "@" in parsed_joined.netloc else parsed_joined.netloc[:253])
    return joined


def fetch_html(
    source_url: str,
    fetch_mode: str,
    *,
    progress: Callable[[str, str], None] | None = None,
) -> FetchedDocument:
    if fetch_mode == "browser":
        return fetch_html_browser(source_url, progress=progress)
    return fetch_html_http(source_url, progress=progress)


def fetch_html_http(
    source_url: str,
    *,
    progress: Callable[[str, str], None] | None = None,
) -> FetchedDocument:
    started_at = time.perf_counter()
    opener = build_opener()
    req = Request(
        source_url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
        },
        method="GET",
    )

    emit_progress(progress, "Fetching content", "Downloading the page HTML over HTTP.")
    log_event(logging.INFO, "upstream_fetch_started", fetch_mode="http", source_host=source_host(source_url))
    try:
        with opener.open(req, timeout=15) as response:
            status_code = response.status
            content_type = response.headers.get_content_type()
            final_url = response.geturl()
            parsed_final = urlparse(final_url)
            if parsed_final.scheme not in {"http", "https"} or not parsed_final.netloc:
                log_event(
                    logging.WARNING,
                    "upstream_fetch_failed",
                    fetch_mode="http",
                    source_host=source_host(source_url),
                    duration_ms=get_elapsed_ms(started_at),
                    error=f"Blocked redirect to unsupported URL: {final_url}",
                )
                raise ValueError(f"Blocked redirect to unsupported URL: {final_url}")
            if content_type not in {"text/html", "application/xhtml+xml"} | FEED_TYPES:
                log_event(
                    logging.WARNING,
                    "upstream_fetch_failed",
                    fetch_mode="http",
                    source_host=source_host(source_url),
                    status_code=status_code,
                    content_type=content_type,
                    duration_ms=get_elapsed_ms(started_at),
                    error=f"Expected HTML but received {content_type}.",
                )
                raise ValueError(f"Expected HTML but received {content_type}.")
            data = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        log_event(
            logging.WARNING,
            "upstream_fetch_failed",
            fetch_mode="http",
            source_host=source_host(source_url),
            status_code=exc.code,
            duration_ms=get_elapsed_ms(started_at),
            error=f"Upstream HTTP error: {exc.code} {exc.reason}",
        )
        raise ValueError(f"Upstream HTTP error: {exc.code} {exc.reason}") from exc
    except URLError as exc:
        log_event(
            logging.WARNING,
            "upstream_fetch_failed",
            fetch_mode="http",
            source_host=source_host(source_url),
            duration_ms=get_elapsed_ms(started_at),
            error=f"Upstream connection error: {exc.reason}",
        )
        raise ValueError(f"Upstream connection error: {exc.reason}") from exc

    if len(data) > MAX_RESPONSE_BYTES:
        log_event(
            logging.WARNING,
            "upstream_fetch_failed",
            fetch_mode="http",
            source_host=source_host(source_url),
            status_code=status_code,
            duration_ms=get_elapsed_ms(started_at),
            error="Source page exceeded the 2 MB response limit.",
        )
        raise ValueError("Source page exceeded the 2 MB response limit.")

    feed_html = feed_to_html(data) if content_type in FEED_TYPES else None
    if content_type in FEED_TYPES and feed_html is None:
        log_event(
            logging.WARNING,
            "upstream_fetch_failed",
            fetch_mode="http",
            source_host=source_host(source_url),
            status_code=status_code,
            content_type=content_type,
            duration_ms=get_elapsed_ms(started_at),
            error=f"Expected HTML but received {content_type}.",
        )
        raise ValueError(f"Expected HTML but received {content_type}.")

    log_event(
        logging.INFO,
        "upstream_fetch_completed",
        fetch_mode="http",
        source_host=source_host(source_url),
        status_code=status_code,
        final_url_host=urlparse(final_url).netloc,
        content_type=content_type,
        bytes_read=len(data),
        duration_ms=get_elapsed_ms(started_at),
    )
    return FetchedDocument(
        html=data.decode("utf-8", errors="replace") if feed_html is None else feed_html,
        final_url=final_url,
        is_feed=feed_html is not None,
    )


def fetch_html_browser(
    source_url: str,
    *,
    progress: Callable[[str, str], None] | None = None,
) -> FetchedDocument:
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Browser mode requires Playwright. Install the optional browser dependency first."
        ) from exc

    parsed_source = urlparse(source_url)
    started_at = time.perf_counter()
    blocked_requests = {"resource_type": 0, "scheme": 0, "offsite": 0}

    log_event(logging.INFO, "upstream_fetch_started", fetch_mode="browser", source_host=source_host(source_url))

    try:
        emit_progress(progress, "Launching browser", "Opening the page in Nightfeed's browser.")
        with sync_playwright() as playwright, shared_browser.attach(playwright) as browser, closing(browser.contexts[0].new_page()) as page:
            page.set_default_navigation_timeout(15000)
            page.set_default_timeout(15000)

            def handle_route(route):
                resource_type = route.request.resource_type
                parsed_request = urlparse(route.request.url)
                if resource_type in {"image", "media", "font", "websocket"}:
                    blocked_requests["resource_type"] += 1
                    route.abort()
                    return
                if parsed_request.scheme not in {"http", "https"}:
                    blocked_requests["scheme"] += 1
                    route.abort()
                    return
                if parsed_request.netloc and parsed_request.netloc != parsed_source.netloc:
                    blocked_requests["offsite"] += 1
                    # A page that sends itself to another site stays as it is, instead of turning into an error.
                    leaving = route.request.is_navigation_request() and route.request.frame == page.main_frame
                    route.abort("aborted" if leaving else "failed")
                    return
                route.continue_()

            page.route("**/*", handle_route)
            page.add_init_script("""
                window.open = () => null;
                // Stopping this from outside, as below, would also stop a page that is still loading.
                if (window === window.top) window.navigation?.addEventListener('navigate', (event) => {
                  if (event.cancelable && new URL(event.destination.url).host !== location.host) event.preventDefault();
                });
            """)
            page.on("popup", lambda popup: popup.close())

            emit_progress(progress, "Fetching content", "Loading the rendered page in the browser.")
            response = page.goto(source_url, wait_until="domcontentloaded")
            if response is None:
                log_event(
                    logging.WARNING,
                    "upstream_fetch_failed",
                    fetch_mode="browser",
                    source_host=source_host(source_url),
                    duration_ms=get_elapsed_ms(started_at),
                    error="Browser mode did not receive a document response.",
                )
                raise ValueError("Browser mode did not receive a document response.")
            if not response.ok:
                log_event(
                    logging.WARNING,
                    "upstream_fetch_failed",
                    fetch_mode="browser",
                    source_host=source_host(source_url),
                    status_code=response.status,
                    duration_ms=get_elapsed_ms(started_at),
                    error=f"Upstream HTTP error: {response.status} {response.status_text}",
                )
                raise ValueError(f"Upstream HTTP error: {response.status} {response.status_text}")

            final_url = urlparse(page.url)
            if final_url.scheme not in {"http", "https"} or not final_url.netloc:
                log_event(
                    logging.WARNING,
                    "upstream_fetch_failed",
                    fetch_mode="browser",
                    source_host=source_host(source_url),
                    duration_ms=get_elapsed_ms(started_at),
                    error=f"Blocked redirect to unsupported URL: {page.url}",
                )
                raise ValueError(f"Blocked redirect to unsupported URL: {page.url}")

            emit_progress(progress, "Rendering page", "Waiting briefly for the topic list to settle.")
            page.wait_for_timeout(1000)
            html = page.content()
            if len(html.encode("utf-8")) > MAX_RESPONSE_BYTES:
                log_event(
                    logging.WARNING,
                    "upstream_fetch_failed",
                    fetch_mode="browser",
                    source_host=source_host(source_url),
                    status_code=response.status,
                    duration_ms=get_elapsed_ms(started_at),
                    error="Source page exceeded the 2 MB response limit.",
                )
                raise ValueError("Source page exceeded the 2 MB response limit.")

            log_event(
                logging.INFO,
                "upstream_fetch_completed",
                fetch_mode="browser",
                source_host=source_host(source_url),
                status_code=response.status,
                final_url_host=final_url.netloc,
                bytes_read=len(html.encode("utf-8")),
                blocked_requests=blocked_requests,
                duration_ms=get_elapsed_ms(started_at),
            )
            return FetchedDocument(
                html=html,
                final_url=page.url,
            )
    except PlaywrightError as exc:
        log_event(
            logging.ERROR,
            "upstream_fetch_failed",
            exc_info=(type(exc), exc, exc.__traceback__),
            fetch_mode="browser",
            source_host=source_host(source_url),
            duration_ms=get_elapsed_ms(started_at),
            error=f"Browser mode failed: {exc}",
        )
        raise RuntimeError(f"Browser mode failed: {exc}") from exc


def render_rss(config: FeedRequest, entries: Iterable[FeedEntry]) -> str:
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = config.feed_title
    ET.SubElement(channel, "link").text = config.source_url
    ET.SubElement(
        channel, "description"
    ).text = f"Generated from {config.source_url} using {config.fetch_mode} mode."
    ET.SubElement(channel, "lastBuildDate").text = format_datetime(datetime.now(timezone.utc))

    for entry in entries:
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = entry.title
        ET.SubElement(item, "link").text = entry.link
        ET.SubElement(item, "guid").text = entry.link
        ET.SubElement(item, "pubDate").text = format_datetime(entry.published_at)
        if entry.summary:
            ET.SubElement(item, "description").text = entry.summary

    return ET.tostring(rss, encoding="utf-8", xml_declaration=True).decode("utf-8")


def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                feed_token TEXT NOT NULL UNIQUE,
                feed_title TEXT NOT NULL,
                source_url TEXT NOT NULL,
                item_selector TEXT NOT NULL,
                title_selector TEXT NOT NULL,
                link_selector TEXT NOT NULL,
                summary_selector TEXT NOT NULL,
                filter_rules TEXT NOT NULL DEFAULT '',
                exclude_filter_rules TEXT NOT NULL DEFAULT '',
                max_items INTEGER NOT NULL,
                refresh_interval_minutes INTEGER NOT NULL,
                fetch_mode TEXT NOT NULL,
                notify_on_success INTEGER NOT NULL DEFAULT 0,
                notify_on_failure INTEGER NOT NULL DEFAULT 1,
                notify_failure_categories TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                last_status TEXT NOT NULL DEFAULT 'idle',
                last_error TEXT NOT NULL DEFAULT '',
                last_refreshed_at TEXT NOT NULL DEFAULT '',
                refresh_anchor_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id INTEGER,
                event_type TEXT NOT NULL,
                severity TEXT NOT NULL,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                source_url TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                read_at TEXT,
                emailed_at TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                FOREIGN KEY(profile_id) REFERENCES profiles(id) ON DELETE SET NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS feed_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                link TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                discovered_at TEXT NOT NULL,
                UNIQUE(profile_id, link),
                FOREIGN KEY(profile_id) REFERENCES profiles(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                timezone_name TEXT NOT NULL,
                public_base_url TEXT NOT NULL DEFAULT '',
                smtp_enabled INTEGER NOT NULL DEFAULT 0,
                smtp_host TEXT NOT NULL DEFAULT '',
                smtp_port INTEGER NOT NULL DEFAULT 0,
                smtp_username TEXT NOT NULL DEFAULT '',
                smtp_password TEXT NOT NULL DEFAULT '',
                smtp_use_tls INTEGER NOT NULL DEFAULT 1,
                smtp_to_email TEXT NOT NULL DEFAULT '',
                smtp_from_email TEXT NOT NULL DEFAULT ''
            )
            """
        )
        ensure_column(conn, "app_settings", "public_base_url", "TEXT NOT NULL DEFAULT ''")
        if "seen_at" not in {row[1] for row in conn.execute("PRAGMA table_info(feed_items)")}:
            ensure_column(conn, "feed_items", "seen_at", "TEXT")
            conn.execute("UPDATE feed_items SET seen_at = ?", (utcnow_text(),))
        conn.execute("CREATE INDEX IF NOT EXISTS idx_feed_items_seen ON feed_items(seen_at, discovered_at DESC, id DESC)")
        for column in ("saved_at", "updated_at", "update_seen_at"):
            ensure_column(conn, "feed_items", column, "TEXT")
        ensure_column(conn, "feed_items", "changes_json", "TEXT NOT NULL DEFAULT '[]'")
        ensure_column(conn, "app_settings", "smtp_enabled", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(conn, "app_settings", "smtp_host", "TEXT NOT NULL DEFAULT ''")
        ensure_column(conn, "app_settings", "smtp_port", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(conn, "app_settings", "smtp_username", "TEXT NOT NULL DEFAULT ''")
        ensure_column(conn, "app_settings", "smtp_password", "TEXT NOT NULL DEFAULT ''")
        ensure_column(conn, "app_settings", "smtp_use_tls", "INTEGER NOT NULL DEFAULT 1")
        ensure_column(conn, "app_settings", "smtp_to_email", "TEXT NOT NULL DEFAULT ''")
        ensure_column(conn, "app_settings", "smtp_from_email", "TEXT NOT NULL DEFAULT ''")
        conn.execute(
            """
            INSERT OR IGNORE INTO app_settings (
                id, timezone_name, public_base_url, smtp_enabled, smtp_host, smtp_port, smtp_username,
                smtp_password, smtp_use_tls, smtp_to_email, smtp_from_email
            )
            VALUES (1, 'UTC', '', 0, '', 0, '', '', 1, '', '')
            """
        )
        conn.execute(
            """
            UPDATE app_settings
            SET smtp_port = 0, smtp_from_email = ''
            WHERE id = 1
              AND smtp_enabled = 0
              AND smtp_host = ''
              AND smtp_username = ''
              AND smtp_password = ''
              AND smtp_to_email = ''
              AND smtp_port = 587
              AND smtp_from_email = 'Nightfeed <noreply@example.com>'
            """
        )
        ensure_column(conn, "profiles", "filter_rules", "TEXT NOT NULL DEFAULT ''")
        ensure_column(conn, "profiles", "exclude_filter_rules", "TEXT NOT NULL DEFAULT ''")
        ensure_column(conn, "profiles", "notify_on_success", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(conn, "profiles", "notify_on_failure", "INTEGER NOT NULL DEFAULT 1")
        ensure_column(conn, "profiles", "notify_failure_categories", "TEXT NOT NULL DEFAULT ''")
        ensure_column(conn, "profiles", "refresh_anchor_at", "TEXT NOT NULL DEFAULT ''")
        ensure_column(conn, "profiles", "cron_expression", "TEXT NOT NULL DEFAULT ''")
        ensure_column(conn, "profiles", "schedule_timezone", "TEXT NOT NULL DEFAULT 'UTC'")
        conn.execute("UPDATE profiles SET schedule_timezone = (SELECT timezone_name FROM app_settings WHERE id = 1)")
        ensure_column(conn, "profiles", "priority", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(conn, "profiles", "allowed_link_host", "TEXT NOT NULL DEFAULT ''")
        ensure_column(conn, "profiles", "blocked_link_host", "TEXT NOT NULL DEFAULT ''")
        conn.execute(
            """
            UPDATE profiles
            SET notify_failure_categories = CASE
                WHEN notify_on_failure = 1 THEN ?
                ELSE '[]'
            END
            WHERE notify_failure_categories = ''
            """,
            (json.dumps(list(FAILURE_NOTIFICATION_CATEGORIES)),),
        )
        conn.commit()


    initialize_push(db_path)
    from .tasks import initialize as initialize_tasks
    initialize_tasks(db_path)


def connect_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_column(conn: sqlite3.Connection, table_name: str, column_name: str, definition: str) -> None:
    columns = {
        row[1]
        for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    }
    if column_name not in columns:
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}")


def get_app_settings(db_path: Path) -> AppSettings:
    with closing(connect_db(db_path)) as conn:
        row = conn.execute(
            """
            SELECT timezone_name, public_base_url, smtp_enabled, smtp_host, smtp_port, smtp_username,
                   smtp_password, smtp_use_tls, smtp_to_email, smtp_from_email
            FROM app_settings
            WHERE id = 1
            """
        ).fetchone()
    if row is None:
        return AppSettings()
    return AppSettings(
        timezone_name=row["timezone_name"],
        public_base_url=row["public_base_url"],
        smtp_enabled=bool(row["smtp_enabled"]),
        smtp_host=row["smtp_host"],
        smtp_port=row["smtp_port"],
        smtp_username=row["smtp_username"],
        smtp_password=row["smtp_password"],
        smtp_use_tls=bool(row["smtp_use_tls"]),
        smtp_to_email=row["smtp_to_email"],
        smtp_from_email=row["smtp_from_email"],
    )


def update_app_settings(
    db_path: Path,
    *,
    timezone_name: str,
    public_base_url: str,
    smtp_enabled: str,
    smtp_host: str,
    smtp_port: str,
    smtp_username: str,
    smtp_password: str,
    smtp_use_tls: str,
    smtp_to_email: str,
    smtp_from_email: str,
) -> AppSettings:
    existing_settings = get_app_settings(db_path)
    normalized_settings = normalize_app_settings(
        existing_settings,
        timezone_name=timezone_name,
        public_base_url=public_base_url,
        smtp_enabled=smtp_enabled,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_username=smtp_username,
        smtp_password=smtp_password,
        smtp_use_tls=smtp_use_tls,
        smtp_to_email=smtp_to_email,
        smtp_from_email=smtp_from_email,
    )
    with closing(connect_db(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO app_settings (
                id, timezone_name, public_base_url, smtp_enabled, smtp_host, smtp_port, smtp_username,
                smtp_password, smtp_use_tls, smtp_to_email, smtp_from_email
            )
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                timezone_name = excluded.timezone_name,
                public_base_url = excluded.public_base_url,
                smtp_enabled = excluded.smtp_enabled,
                smtp_host = excluded.smtp_host,
                smtp_port = excluded.smtp_port,
                smtp_username = excluded.smtp_username,
                smtp_password = excluded.smtp_password,
                smtp_use_tls = excluded.smtp_use_tls,
                smtp_to_email = excluded.smtp_to_email,
                smtp_from_email = excluded.smtp_from_email
            """,
            (
                normalized_settings.timezone_name,
                normalized_settings.public_base_url,
                int(normalized_settings.smtp_enabled),
                normalized_settings.smtp_host,
                normalized_settings.smtp_port,
                normalized_settings.smtp_username,
                normalized_settings.smtp_password,
                int(normalized_settings.smtp_use_tls),
                normalized_settings.smtp_to_email,
                normalized_settings.smtp_from_email,
            ),
        )
        conn.execute("UPDATE profiles SET schedule_timezone = ?", (normalized_settings.timezone_name,))
        conn.commit()
    return normalized_settings


def settings_from_form(form: Any) -> AppSettings:
    return AppSettings(
        timezone_name=form.get("timezone_name", "").strip() or "UTC",
        public_base_url=form.get("public_base_url", "").strip(),
        smtp_enabled=parse_checkbox(form.get("smtp_enabled", "")),
        smtp_host=form.get("smtp_host", "").strip(),
        smtp_port=parse_int_or_default(form.get("smtp_port", ""), 0),
        smtp_username=form.get("smtp_username", "").strip(),
        smtp_password=form.get("smtp_password", ""),
        smtp_use_tls=parse_checkbox(form.get("smtp_use_tls")),
        smtp_to_email=form.get("smtp_to_email", "").strip(),
        smtp_from_email=form.get("smtp_from_email", "").strip(),
    )


def normalize_app_settings(
    existing_settings: AppSettings,
    *,
    timezone_name: str,
    public_base_url: str,
    smtp_enabled: str,
    smtp_host: str,
    smtp_port: str,
    smtp_username: str,
    smtp_password: str,
    smtp_use_tls: str,
    smtp_to_email: str,
    smtp_from_email: str,
) -> AppSettings:
    normalized_timezone = parse_timezone_name(timezone_name)
    normalized_public_base_url = parse_public_base_url(public_base_url)
    normalized_smtp_enabled = parse_checkbox(smtp_enabled)
    normalized_smtp_password = smtp_password if smtp_password else existing_settings.smtp_password
    normalized_smtp_port = parse_smtp_port(smtp_port, default=existing_settings.smtp_port)
    normalized_smtp_use_tls = parse_checkbox(smtp_use_tls)
    normalized_smtp_from_email = parse_mailbox(smtp_from_email, "From email") if normalized_smtp_enabled else smtp_from_email.strip()
    normalized_smtp_to_email = parse_mailbox(smtp_to_email, "To email") if normalized_smtp_enabled else smtp_to_email.strip()
    normalized_smtp_host = smtp_host.strip()
    normalized_smtp_username = smtp_username.strip()
    if normalized_smtp_enabled:
        if normalized_smtp_port == 0:
            raise ValueError("SMTP port is required.")
        require_text(normalized_smtp_host, "SMTP host")
        require_text(normalized_smtp_username, "SMTP username")
        require_text(normalized_smtp_password, "SMTP password")
    else:
        normalized_smtp_host = normalized_smtp_host or existing_settings.smtp_host
        normalized_smtp_username = normalized_smtp_username or existing_settings.smtp_username
        normalized_smtp_from_email = normalized_smtp_from_email or existing_settings.smtp_from_email
        normalized_smtp_to_email = normalized_smtp_to_email or existing_settings.smtp_to_email
    return AppSettings(
        timezone_name=normalized_timezone,
        public_base_url=normalized_public_base_url,
        smtp_enabled=normalized_smtp_enabled,
        smtp_host=normalized_smtp_host,
        smtp_port=normalized_smtp_port,
        smtp_username=normalized_smtp_username,
        smtp_password=normalized_smtp_password,
        smtp_use_tls=normalized_smtp_use_tls,
        smtp_to_email=normalized_smtp_to_email,
        smtp_from_email=normalized_smtp_from_email,
    )


def validate_settings_form(db_path: Path, form: Any) -> AppSettings:
    return normalize_app_settings(
        get_app_settings(db_path),
        timezone_name=form.get("timezone_name", ""),
        public_base_url=form.get("public_base_url", ""),
        smtp_enabled=form.get("smtp_enabled", ""),
        smtp_host=form.get("smtp_host", ""),
        smtp_port=form.get("smtp_port", ""),
        smtp_username=form.get("smtp_username", ""),
        smtp_password=form.get("smtp_password", ""),
        smtp_use_tls=form.get("smtp_use_tls"),
        smtp_to_email=form.get("smtp_to_email", ""),
        smtp_from_email=form.get("smtp_from_email", ""),
    )


def update_settings_route_from_form(db_path: Path, form: Any) -> AppSettings:
    return update_app_settings(
        db_path,
        timezone_name=form.get("timezone_name", ""),
        public_base_url=form.get("public_base_url", ""),
        smtp_enabled=form.get("smtp_enabled", ""),
        smtp_host=form.get("smtp_host", ""),
        smtp_port=form.get("smtp_port", ""),
        smtp_username=form.get("smtp_username", ""),
        smtp_password=form.get("smtp_password", ""),
        smtp_use_tls=form.get("smtp_use_tls"),
        smtp_to_email=form.get("smtp_to_email", ""),
        smtp_from_email=form.get("smtp_from_email", ""),
    )


def create_profile(db_path: Path, config: FeedRequest) -> StoredProfile:
    config.schedule_timezone = get_app_settings(db_path).timezone_name
    with closing(connect_db(db_path)) as conn:
        profile_id = write_profile_config(conn, config)
        conn.commit()
    profile = get_profile_by_id(db_path, profile_id)
    if profile is None:
        raise RuntimeError("Failed to load the saved profile.")
    return profile


def write_profile_config(conn: sqlite3.Connection, config: FeedRequest, profile_id: int | None = None) -> int:
    """Shared transactional save for assistant drafts; caller owns the transaction."""
    from dataclasses import asdict
    values = asdict(config)
    values['notify_on_success'] = int(config.notify_on_success)
    values['notify_on_failure'] = int(config.notify_on_failure)
    values['notify_failure_categories'] = encode_failure_categories(config.notify_failure_categories)
    now = utcnow_text()
    if profile_id is None:
        values.update(feed_token=secrets.token_urlsafe(18), active=1, last_status='idle', last_error='',
                      last_refreshed_at='', refresh_anchor_at=now, created_at=now, updated_at=now)
        columns = list(values)
        cursor = conn.execute('INSERT INTO profiles (' + ','.join(columns) + ') VALUES (' + ','.join('?' for _ in columns) + ')', tuple(values.values()))
        return int(cursor.lastrowid)
    values.update(last_status='idle', last_error='', updated_at=now)
    cursor = conn.execute('UPDATE profiles SET ' + ','.join(column + '=?' for column in values) + ' WHERE id=?',
                          (*values.values(), profile_id))
    if not cursor.rowcount:
        raise ValueError('Feed not found.')
    return profile_id


def update_profile(db_path: Path, profile_id: int, config: FeedRequest) -> StoredProfile:
    config.schedule_timezone = get_app_settings(db_path).timezone_name
    with closing(connect_db(db_path)) as conn:
        write_profile_config(conn, config, profile_id)
        conn.commit()
    profile = get_profile_by_id(db_path, profile_id)
    if profile is None:
        raise RuntimeError("Failed to load the updated profile.")
    return profile


def delete_profile(db_path: Path, profile_id: int) -> None:
    if get_profile_by_id(db_path, profile_id) is None:
        raise ValueError("Profile not found.")

    with closing(connect_db(db_path)) as conn:
        from . import tasks
        tasks.remove_feed(conn, profile_id)
        conn.execute("DELETE FROM feed_items WHERE profile_id = ?", (profile_id,))
        conn.execute("DELETE FROM notifications WHERE profile_id = ?", (profile_id,))
        conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
        conn.commit()


def purge_feed_items(db_path: Path, profile_id: int) -> None:
    if get_profile_by_id(db_path, profile_id) is None:
        raise ValueError("Profile not found.")

    now = utcnow_text()
    with closing(connect_db(db_path)) as conn:
        conn.execute("DELETE FROM feed_items WHERE profile_id = ?", (profile_id,))
        conn.execute(
            """
            UPDATE profiles
            SET updated_at = ?, last_status = 'idle', last_error = ''
            WHERE id = ?
            """,
            (now, profile_id),
        )
        conn.commit()


def set_profile_active(db_path: Path, profile_id: int, *, active: bool) -> StoredProfile:
    profile = get_profile_by_id(db_path, profile_id)
    if profile is None:
        raise ValueError("Profile not found.")

    now = utcnow_text()
    with closing(connect_db(db_path)) as conn:
        if active:
            conn.execute(
                """
                UPDATE profiles
                SET active = 1, last_status = 'idle', last_error = '', refresh_anchor_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, profile_id),
            )
        else:
            conn.execute(
                """
                UPDATE profiles
                SET active = 0, last_status = 'disabled', last_error = '', updated_at = ?
                WHERE id = ?
                """,
                (now, profile_id),
            )
        conn.commit()

    updated = get_profile_by_id(db_path, profile_id)
    if updated is None:
        raise RuntimeError("Failed to load the updated profile.")
    return updated


def list_profiles(db_path: Path) -> list[StoredProfile]:
    with closing(connect_db(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT p.*, COUNT(fi.id) AS item_count
            FROM profiles p
            LEFT JOIN feed_items fi ON fi.profile_id = p.id
            GROUP BY p.id
            ORDER BY p.created_at DESC
            """
        ).fetchall()
    return [profile_from_row(row) for row in rows]


def navigation_summary(db_path: Path) -> dict[str, Any]:
    """Menu entries and their counts. Like the list, counts are titles rather than items."""
    with closing(connect_db(db_path)) as conn:
        feeds = [dict(row) for row in conn.execute("SELECT id, feed_title, active, last_status FROM profiles ORDER BY created_at DESC")]
        rows = conn.execute("SELECT profile_id, title, link, seen_at, saved_at FROM feed_items WHERE seen_at IS NULL OR saved_at IS NOT NULL").fetchall()
    new, saved = {}, set()
    for row in rows:
        key = grouping.group_key(row["title"], row["link"])
        if row["seen_at"] is None:
            new.setdefault(row["profile_id"], set()).add(key)
        if row["saved_at"] is not None:
            saved.add(key)
    for feed in feeds:
        feed["new_count"] = len(new.get(feed["id"], ()))
    return {"feeds": feeds, "new_count": len(set().union(*new.values())), "saved_count": len(saved)}


RELEASE_TITLE = re.compile(r"^(?P<name>[^\[\]]*?\S)\s*\((?P<year>(?:19|20)\d{2})\)\s*(?P<rest>.+)$", re.DOTALL)
RELEASE_QUALITY = re.compile(r"(?<![A-Za-z0-9])(?:4K|(?:2160|1440|1080|720|576|480|360)p)(?![A-Za-z0-9])", re.IGNORECASE)
RELEASE_LANGUAGES = {
    "malayalam": "Malayalam", "mal": "Malayalam", "tamil": "Tamil", "tam": "Tamil", "telugu": "Telugu", "tel": "Telugu",
    "hindi": "Hindi", "hin": "Hindi", "kannada": "Kannada", "kan": "Kannada", "english": "English", "eng": "English",
    "french": "French", "fre": "French", "japanese": "Japanese", "jap": "Japanese", "korean": "Korean", "kor": "Korean",
    "bengali": "Bengali", "marathi": "Marathi", "punjabi": "Punjabi", "spanish": "Spanish", "german": "German",
}


def topic_label(title: str) -> dict[str, Any]:
    """Split a release-style title into a short name and its details; leave any other title whole."""
    match = RELEASE_TITLE.match(title.strip())
    if not match or not RELEASE_QUALITY.search(match["rest"]):
        return {"name": title, "details": "", "season": "", "languages": [], "qualities": []}
    languages = dict.fromkeys(RELEASE_LANGUAGES[word] for word in re.findall(r"[a-z]+", match["rest"].lower()) if word in RELEASE_LANGUAGES)
    qualities = dict.fromkeys(value.upper() if value.lower() == "4k" else value.lower() for value in RELEASE_QUALITY.findall(match["rest"]))
    season = grouping.SEASON.search(match["rest"])
    return release_label(f"{match['name']} ({match['year']})", f"Season {int(season.group(1))}" if season else "", list(languages), list(qualities))


def release_label(name: str, season: str, languages: list[str], qualities: list[str]) -> dict[str, Any]:
    return {"name": name, "season": season, "languages": languages, "qualities": qualities,
            "details": " · ".join(filter(None, (season, ", ".join(languages), ", ".join(qualities))))}


def group_label(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Name a group after its first item that has a name, with every language and quality in the group."""
    labels = [item["label"] for item in items if item["label"]["details"]]
    if not labels:
        return items[0]["label"]
    return release_label(labels[0]["name"], labels[0]["season"],
                         *(list(dict.fromkeys(value for label in labels for value in label[key])) for key in ("languages", "qualities")))


def get_profile_by_id(db_path: Path, profile_id: int) -> StoredProfile | None:
    with closing(connect_db(db_path)) as conn:
        row = conn.execute(
            """
            SELECT p.*, COUNT(fi.id) AS item_count
            FROM profiles p
            LEFT JOIN feed_items fi ON fi.profile_id = p.id
            WHERE p.id = ?
            GROUP BY p.id
            """,
            (profile_id,),
        ).fetchone()
    return profile_from_row(row) if row else None


def get_profile_by_token(db_path: Path, token: str) -> StoredProfile | None:
    with closing(connect_db(db_path)) as conn:
        row = conn.execute(
            """
            SELECT p.*, COUNT(fi.id) AS item_count
            FROM profiles p
            LEFT JOIN feed_items fi ON fi.profile_id = p.id
            WHERE p.feed_token = ?
            GROUP BY p.id
            """,
            (token,),
        ).fetchone()
    return profile_from_row(row) if row else None


def refresh_due_profiles(db_path: Path) -> None:
    profiles = list_profiles(db_path)
    due_profiles = [profile for profile in profiles if profile.active and should_refresh(profile)]
    refreshed_count = 0
    failed_count = 0

    if due_profiles:
        log_event(
            logging.INFO,
            "scheduler_refresh_sweep_started",
            database_path=db_path,
            total_profile_count=len(profiles),
            due_profile_count=len(due_profiles),
        )

    for profile in due_profiles:
        try:
            refresh_profile(db_path, profile.id)
            refreshed_count += 1
        except RuntimeError as exc:
            failed_count += 1
            log_event(
                logging.WARNING,
                "scheduler_profile_refresh_failed",
                profile_id=profile.id,
                source_host=source_host(profile.source_url),
                fetch_mode=profile.fetch_mode,
                error=str(exc),
            )

    if due_profiles or failed_count:
        log_event(
            logging.INFO,
            "scheduler_refresh_sweep_completed",
            database_path=db_path,
            total_profile_count=len(profiles),
            due_profile_count=len(due_profiles),
            refreshed_profile_count=refreshed_count,
            failed_profile_count=failed_count,
        )


def should_refresh(profile: StoredProfile) -> bool:
    due_at = get_next_refresh_at(profile)
    if due_at is None:
        return False
    return datetime.now(timezone.utc) >= due_at


def get_next_refresh_at(profile: StoredProfile) -> datetime | None:
    if not profile.active:
        return None
    if profile.refresh_interval_minutes == 0 and not profile.cron_expression:
        return None
    base_candidates = [value for value in (profile.last_refreshed_at, profile.refresh_anchor_at) if value]
    if not base_candidates and profile.created_at:
        base_candidates = [profile.created_at]
    if not base_candidates:
        return None
    due_base = max(datetime.fromisoformat(value) for value in base_candidates)
    if profile.cron_expression:
        return croniter(profile.cron_expression, due_base.astimezone(ZoneInfo(profile.schedule_timezone))).get_next(datetime).astimezone(timezone.utc)
    return due_base + timedelta(minutes=profile.refresh_interval_minutes)


def refresh_profile(db_path: Path, profile_id: int, *, document: FetchedDocument | None = None, include_item_ids: bool = False) -> dict:
    profile = get_profile_by_id(db_path, profile_id)
    if profile is None:
        raise ValueError("Profile not found.")
    if not profile.active:
        raise RuntimeError("Feed is disabled.")

    now = utcnow_text()
    refresh_started_at = time.perf_counter()
    log_event(
        logging.INFO,
        "profile_refresh_started",
        profile_id=profile_id,
        source_host=source_host(profile.source_url),
        fetch_mode=profile.fetch_mode,
        refresh_interval_minutes=profile.refresh_interval_minutes,
    )
    request_config = profile.to_feed_request()
    stages = []
    def record_stage(title: str, detail: str) -> None:
        stages.append({"title": title, "detail": detail, "elapsed_ms": get_elapsed_ms(refresh_started_at)})
    context = {"fetch_mode": profile.fetch_mode, "item_selector": profile.item_selector,
               "title_selector": profile.title_selector, "link_selector": profile.link_selector,
               "summary_selector": profile.summary_selector, "filter_rules": profile.filter_rules,
               "exclude_filter_rules": profile.exclude_filter_rules, "max_items": profile.max_items}
    try:
        entries = extract_feed_entries(request_config, progress=record_stage, **({'document': document} if document is not None else {}))
    except Exception as exc:
        with closing(connect_db(db_path)) as conn:
            conn.execute(
                """
                UPDATE profiles
                SET last_status = 'error', last_error = ?, blocked_link_host = ?, last_refreshed_at = ?, refresh_anchor_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (str(exc), getattr(exc, "host", ""), now, now, now, profile_id),
            )
            conn.commit()
        failed_profile = get_profile_by_id(db_path, profile_id) or profile
        maybe_send_refresh_notification(
            db_path,
            failed_profile,
            status="error",
            source_url=request_config.source_url,
            refreshed_at=now,
            error_message=str(exc),
            report={"context": context, "stages": stages, "duration_ms": get_elapsed_ms(refresh_started_at),
                    "errors": refresh_error_details(exc)},
        )
        log_event(
            logging.WARNING,
            "profile_refresh_failed",
            profile_id=profile_id,
            source_host=source_host(request_config.source_url),
            fetch_mode=profile.fetch_mode,
            duration_ms=get_elapsed_ms(refresh_started_at),
            error=str(exc),
        )
        raise RuntimeError(str(exc)) from exc

    changes = {"new_items": 0, "updated_items": 0}
    changed_entries = []
    task_items = []
    with closing(connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for entry in entries:
            existing = conn.execute(
                "SELECT title, summary, seen_at, updated_at, update_seen_at, changes_json FROM feed_items WHERE profile_id = ? AND link = ?",
                (profile_id, entry.link),
            ).fetchone()
            if existing is None:
                changes["new_items"] += 1
            elif existing["title"] != entry.title or existing["summary"] != entry.summary:
                changes["updated_items"] += 1
            if existing is None or existing["title"] != entry.title or existing["summary"] != entry.summary:
                changed_entries.append({"kind": "new" if existing is None else "updated",
                                        "title": entry.title, "link": entry.link, "summary": entry.summary,
                                        "previous_title": existing["title"] if existing else "",
                                        "previous_summary": existing["summary"] if existing else ""})
            if existing is not None and (existing["title"] != entry.title or existing["summary"] != entry.summary):
                baseline = {key: existing[key] or "" for key in ("title", "summary")}
                if existing["seen_at"] and existing["updated_at"] and existing["updated_at"] > max(existing["seen_at"], existing["update_seen_at"] or ""):
                    for change in json.loads(existing["changes_json"]):
                        baseline[change["field"].lower()] = change["before"]
                topic_changes = [{"field": key.capitalize(), "before": baseline[key], "after": getattr(entry, key)}
                                 for key in ("title", "summary") if baseline[key] != getattr(entry, key)]
                conn.execute("UPDATE feed_items SET updated_at = ?, changes_json = ? WHERE profile_id = ? AND link = ?",
                             (utcnow_text() if topic_changes else None, json.dumps(topic_changes), profile_id, entry.link))
            conn.execute(
                """
                INSERT INTO feed_items (profile_id, title, link, summary, discovered_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, link)
                DO UPDATE SET title = excluded.title, summary = excluded.summary
                """,
                (
                    profile_id,
                    entry.title,
                    entry.link,
                    entry.summary,
                    entry.published_at.isoformat(),
                ),
            )
            if existing is None:
                item_id = conn.execute('SELECT id FROM feed_items WHERE profile_id=? AND link=?', (profile_id, entry.link)).fetchone()[0]
                task_items.append(dict(id=item_id,title=entry.title,link=entry.link,summary=entry.summary))
        conn.execute(
            """
            UPDATE profiles
            SET source_url = ?, last_status = 'ok', last_error = '', blocked_link_host = '', last_refreshed_at = ?, refresh_anchor_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (request_config.source_url, now, now, now, profile_id),
        )
        from .tasks import process_refresh
        process_refresh(conn, profile_id, task_items, time.time())
        conn.commit()
    refreshed_profile = get_profile_by_id(db_path, profile_id) or profile
    maybe_send_refresh_notification(
        db_path,
        refreshed_profile,
        status="ok",
        source_url=request_config.source_url,
        refreshed_at=now,
        entry_count=len(entries),
        new_items=changes["new_items"],
        updated_items=changes["updated_items"],
        report={"changes": changed_entries, "context": context, "stages": stages,
                "duration_ms": get_elapsed_ms(refresh_started_at)},
    )
    log_event(
        logging.INFO,
        "profile_refresh_completed",
        profile_id=profile_id,
        source_host=source_host(request_config.source_url),
        fetch_mode=profile.fetch_mode,
        entry_count=len(entries),
        duration_ms=get_elapsed_ms(refresh_started_at),
    )
    if include_item_ids:
        changes['new_item_ids'] = [item['id'] for item in task_items]
    return changes


def mark_topics_seen(db_path: Path, ids: list[int], revisions: dict | None = None) -> list[int]:
    placeholders = ",".join("?" for _ in ids)
    with closing(connect_db(db_path)) as conn:
        conn.execute("UPDATE feed_items SET seen_at = COALESCE(seen_at, ?) WHERE id IN (" + placeholders + ")", [utcnow_text(), *ids])
        for item_id in ids:
            revision = (revisions or {}).get(str(item_id))
            if revision:
                conn.execute("UPDATE feed_items SET update_seen_at = ? WHERE id = ? AND updated_at = ?", (utcnow_text(), item_id, revision))
        rows = conn.execute("SELECT id FROM feed_items WHERE id IN (" + placeholders + ")", ids).fetchall()
        conn.commit()
    return [row[0] for row in rows]


def list_feed_items(db_path: Path, profile_id: int, limit: int, offset: int = 0) -> list[FeedEntry]:
    with closing(connect_db(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT id, title, link, summary, discovered_at, seen_at, saved_at, updated_at, update_seen_at, changes_json
            FROM feed_items
            WHERE profile_id = ?
            ORDER BY discovered_at DESC, id ASC
            LIMIT ? OFFSET ?
            """,
            (profile_id, limit, offset),
        ).fetchall()
    return [
        FeedEntry(
            title=row["title"],
            link=row["link"],
            summary=row["summary"],
            published_at=datetime.fromisoformat(row["discovered_at"]),
            id=row["id"],
            seen_at=row["seen_at"],
            saved_at=row["saved_at"], updated_at=row["updated_at"], update_seen_at=row["update_seen_at"], changes_json=row["changes_json"],
        )
        for row in rows
    ]


def feed_item_page(db_path: Path, profile_id: int, item_id: int) -> int | None:
    """Locate a stored item using the same ordering as list_feed_items."""
    with closing(connect_db(db_path)) as conn:
        row = conn.execute(
            """
            SELECT COUNT(earlier.id) AS preceding
            FROM feed_items target
            LEFT JOIN feed_items earlier ON earlier.profile_id = target.profile_id
                AND (earlier.discovered_at > target.discovered_at
                     OR (earlier.discovered_at = target.discovered_at AND earlier.id < target.id))
            WHERE target.profile_id = ? AND target.id = ?
            GROUP BY target.id
            """,
            (profile_id, item_id),
        ).fetchone()
    return row["preceding"] // 25 + 1 if row is not None else None


def get_feed_item(db_path: Path, profile_id: int, item_id: int) -> FeedEntry | None:
    with closing(connect_db(db_path)) as conn:
        row = conn.execute(
            """
            SELECT id, title, link, summary, discovered_at
            FROM feed_items
            WHERE profile_id = ? AND id = ?
            """,
            (profile_id, item_id),
        ).fetchone()
    if row is None:
        return None
    return FeedEntry(
        title=row["title"],
        link=row["link"],
        summary=row["summary"],
        published_at=datetime.fromisoformat(row["discovered_at"]),
        id=row["id"],
    )


def create_notification(
    db_path: Path,
    *,
    profile_id: int | None,
    event_type: str,
    severity: str,
    category: str,
    title: str,
    message: str,
    source_url: str = "",
    metadata: dict[str, Any] | None = None,
) -> Notification:
    created_at = utcnow_text()
    with closing(connect_db(db_path)) as conn:
        cursor = conn.execute(
            """
            INSERT INTO notifications (
                profile_id, event_type, severity, category, title, message, source_url,
                created_at, read_at, emailed_at, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
            """,
            (
                profile_id,
                event_type,
                severity,
                category,
                title,
                message,
                source_url,
                created_at,
                json.dumps(metadata or {}, sort_keys=True),
            ),
        )
        conn.commit()
        notification_id = int(cursor.lastrowid)
    notification = get_notification(db_path, notification_id)
    if notification is None:
        raise RuntimeError("Failed to load the saved notification.")
    return notification


def get_notification(db_path: Path, notification_id: int) -> Notification | None:
    with closing(connect_db(db_path)) as conn:
        row = conn.execute(
            """
            SELECT n.*, COALESCE(p.feed_title, '') AS profile_title
            FROM notifications n
            LEFT JOIN profiles p ON p.id = n.profile_id
            WHERE n.id = ?
            """,
            (notification_id,),
        ).fetchone()
    return notification_from_row(row) if row is not None else None


def list_notifications(db_path: Path, *, unread_only: bool = False, limit: int = 100) -> list[Notification]:
    query = """
        SELECT n.*, COALESCE(p.feed_title, '') AS profile_title
        FROM notifications n
        LEFT JOIN profiles p ON p.id = n.profile_id
    """
    params: list[Any] = []
    if unread_only:
        query += " WHERE n.read_at IS NULL"
    query += " ORDER BY n.created_at DESC, n.id DESC LIMIT ?"
    params.append(limit)
    with closing(connect_db(db_path)) as conn:
        rows = conn.execute(query, params).fetchall()
    return [notification_from_row(row) for row in rows]


def count_unread_notifications(db_path: Path) -> int:
    with closing(connect_db(db_path)) as conn:
        row = conn.execute("SELECT COUNT(*) AS count FROM notifications WHERE read_at IS NULL").fetchone()
    return int(row["count"]) if row is not None else 0


def mark_notification_read(db_path: Path, notification_id: int) -> None:
    with closing(connect_db(db_path)) as conn:
        conn.execute("UPDATE notifications SET read_at = COALESCE(read_at, ?) WHERE id = ?", (utcnow_text(), notification_id))
        conn.commit()


def mark_all_notifications_read(db_path: Path) -> None:
    with closing(connect_db(db_path)) as conn:
        conn.execute("UPDATE notifications SET read_at = COALESCE(read_at, ?) WHERE read_at IS NULL", (utcnow_text(),))
        conn.commit()


def delete_notification(db_path: Path, notification_id: int) -> None:
    with closing(connect_db(db_path)) as conn:
        conn.execute("DELETE FROM notifications WHERE id = ?", (notification_id,))
        conn.commit()


def delete_read_notifications(db_path: Path) -> None:
    with closing(connect_db(db_path)) as conn:
        conn.execute("DELETE FROM notifications WHERE read_at IS NOT NULL")
        conn.commit()


def mark_notification_emailed(db_path: Path, notification_id: int) -> None:
    with closing(connect_db(db_path)) as conn:
        conn.execute("UPDATE notifications SET emailed_at = COALESCE(emailed_at, ?) WHERE id = ?", (utcnow_text(), notification_id))
        conn.commit()


def notification_from_row(row: sqlite3.Row) -> Notification:
    return Notification(
        id=row["id"],
        profile_id=row["profile_id"],
        profile_title=row["profile_title"],
        event_type=row["event_type"],
        severity=row["severity"],
        category=row["category"],
        title=row["title"],
        message=row["message"],
        source_url=row["source_url"],
        created_at=row["created_at"],
        read_at=row["read_at"] or "",
        emailed_at=row["emailed_at"] or "",
        metadata_json=row["metadata_json"],
    )


def profile_from_row(row: sqlite3.Row) -> StoredProfile:
    return StoredProfile(
        id=row["id"],
        feed_token=row["feed_token"],
        feed_title=row["feed_title"],
        source_url=row["source_url"],
        item_selector=row["item_selector"],
        title_selector=row["title_selector"],
        link_selector=row["link_selector"],
        summary_selector=row["summary_selector"],
        filter_rules=row["filter_rules"],
        exclude_filter_rules=row["exclude_filter_rules"],
        max_items=row["max_items"],
        refresh_interval_minutes=row["refresh_interval_minutes"],
        fetch_mode=row["fetch_mode"],
        notify_on_success=bool(row["notify_on_success"]),
        notify_on_failure=bool(row["notify_on_failure"]),
        notify_failure_categories=decode_failure_categories(row["notify_failure_categories"], bool(row["notify_on_failure"])),
        active=bool(row["active"]),
        last_status=row["last_status"],
        last_error=row["last_error"],
        last_refreshed_at=row["last_refreshed_at"],
        refresh_anchor_at=row["refresh_anchor_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        item_count=row["item_count"],
        cron_expression=row["cron_expression"],
        schedule_timezone=row["schedule_timezone"],
        priority=row["priority"],
        allowed_link_host=row["allowed_link_host"],
        blocked_link_host=row["blocked_link_host"],
    )


def encode_failure_categories(categories: Iterable[str]) -> str:
    return json.dumps(list(normalize_failure_categories(categories)))


def decode_failure_categories(raw_value: str, notify_on_failure: bool = True) -> tuple[str, ...]:
    if not raw_value:
        return FAILURE_NOTIFICATION_CATEGORIES if notify_on_failure else ()
    try:
        decoded = json.loads(raw_value)
    except json.JSONDecodeError:
        decoded = raw_value.split(",")
    if not isinstance(decoded, list):
        return FAILURE_NOTIFICATION_CATEGORIES if notify_on_failure else ()
    return normalize_failure_categories(str(value) for value in decoded)


def utcnow_text() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_feed_url(root_url: str, token: str, public_base_url: str = "") -> str:
    base_url = public_base_url.strip() or root_url
    normalized_base = base_url.rstrip("/") + "/"
    return f"{normalized_base}feeds/{token}.xml"


def parse_checkbox(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if not normalized:
        return default
    return normalized not in {"0", "false", "no", "off"}


def parse_int_or_default(value: str, default: int) -> int:
    try:
        return int(str(value).strip())
    except ValueError:
        return default


def load_feed_payload(db_path: Path, token: str) -> tuple[StoredProfile | None, list[FeedEntry]]:
    profile = get_profile_by_token(db_path, token)
    if profile is None:
        return None, []

    if should_refresh(profile):
        log_event(
            logging.INFO,
            "feed_request_triggered_refresh",
            token_hash=token_fingerprint(token),
            profile_id=profile.id,
            source_host=source_host(profile.source_url),
            fetch_mode=profile.fetch_mode,
        )
        try:
            refresh_profile(db_path, profile.id)
            profile = get_profile_by_token(db_path, token)
        except RuntimeError:
            log_event(
                logging.WARNING,
                "feed_request_refresh_failed",
                token_hash=token_fingerprint(token),
                profile_id=profile.id,
            )
            profile = get_profile_by_token(db_path, token)

    if profile is None:
        return None, []

    entries = list_feed_items(db_path, profile.id, profile.max_items)
    return profile, entries


def format_xml(xml_payload: str) -> str:
    return minidom.parseString(xml_payload.encode("utf-8")).toprettyxml(indent="  ")


def load_timezone(value: str) -> tzinfo:
    timezone_name = value.strip() or "UTC"
    if timezone_name.upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("Timezone must be a valid IANA name such as America/Chicago.") from exc


def parse_timezone_name(value: str) -> str:
    timezone_name = value.strip() or "UTC"
    load_timezone(timezone_name)
    if timezone_name.upper() == "UTC":
        return "UTC"
    return timezone_name


def parse_public_base_url(value: str) -> str:
    public_base_url = value.strip()
    if not public_base_url:
        return ""
    parsed = urlparse(public_base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Public base URL must be a valid URL such as https://rss.example.com.")
    if parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
        raise ValueError("Public base URL must include only scheme and host, without a path or query string.")
    return f"{parsed.scheme}://{parsed.netloc}"


def parse_smtp_port(value: str, *, default: int = 0) -> int:
    normalized = value.strip()
    if not normalized:
        return default
    try:
        port = int(normalized)
    except ValueError as exc:
        raise ValueError("SMTP port must be a number.") from exc
    if port < 1 or port > 65535:
        raise ValueError("SMTP port must be between 1 and 65535.")
    return port


def parse_mailbox(value: str, label: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{label} is required.")
    display_name, email_address = parseaddr(normalized)
    if "@" not in email_address:
        raise ValueError(f"{label} must be a valid email address.")
    return formataddr((display_name, email_address)) if display_name else email_address


def smtp_configured(settings: AppSettings) -> bool:
    return settings.smtp_enabled and bool(settings.smtp_host and settings.smtp_port and settings.smtp_to_email and settings.smtp_from_email)


def classify_refresh_error(exc: BaseException) -> str:
    message = str(exc).casefold()
    if "upstream http error" in message:
        return "http_status"
    if "upstream connection error" in message or "expected html" in message or "response limit" in message:
        return "fetch"
    if "no topic nodes matched" in message:
        return "selector"
    if "matched nodes did not contain usable titles and links" in message:
        return "extraction"
    if "off-site topic links" in message or "topic links must resolve" in message or "blocked redirect" in message:
        return "link_blocked"
    if "browser mode" in message or "playwright" in message:
        return "browser"
    if "smtp" in message:
        return "smtp"
    return "app"


def look_for_lists(address: str) -> tuple[list[Any], str]:
    """Find lists on a page, over plain HTTP first and then in the browser for pages that need scripts.

    The site's own feed is the way in when it refuses the page, or when no list can be found on it. It also comes before
    the page's list when both show the same items, because pages may change their links with every new item.
    """
    from .feed_finder import find_lists

    error = ""
    advertised: list[str] = []
    for mode in ("http", "browser"):
        base = FeedRequest("", address, "", "", "", "", 25, 360, mode)
        try:
            document = fetch_html(address, mode)
            if document.is_feed:
                return [feed_list(document, base, extract_feed_entries)], ""
            lists = find_lists(document, base, extract_feed_entries)
        except (ValueError, RuntimeError) as exc:
            # The browser is optional, so its own trouble never hides what the first attempt said.
            error = error or (str(exc) if mode == "http" else "")
            if re.search(r"http error: (404|410)|expected html|response limit", error, re.IGNORECASE):
                break
            if mode == "http" and re.search(r"http error: (401|403|429)", error, re.IGNORECASE):
                feed = first_feed(usual_feeds(address), base, fetch_html, extract_feed_entries)
                if feed:
                    return [feed], ""
            continue
        if lists:
            named = advertised_feeds(document)
            feed = first_feed(named, replace(base, fetch_mode="http"), fetch_html, extract_feed_entries, matching(document)) if named else None
            return ([feed] if feed else []) + lists, ""
        advertised += [item for item in advertised_feeds(document) if item not in advertised]
    feed = first_feed(advertised, FeedRequest("", address, "", "", "", "", 25, 360, "http"), fetch_html, extract_feed_entries)
    return ([feed], "") if feed else ([], error)


def feed_problem(profile: StoredProfile) -> dict[str, str] | None:
    from .feed_problems import explain
    if not profile.active or profile.last_status != "error":
        return None
    return explain(profile, classify_refresh_error(ValueError(profile.last_error)))


def allow_link_host(db_path: Path, profile_id: int, host: str) -> bool:
    """Approve only the address the last failed check reported, so the approval matches what was shown."""
    with closing(connect_db(db_path)) as conn:
        changed = conn.execute(
            "UPDATE profiles SET allowed_link_host = blocked_link_host, updated_at = ? WHERE id = ? AND blocked_link_host != '' AND blocked_link_host = ?",
            (utcnow_text(), profile_id, host),
        ).rowcount
        conn.commit()
    return bool(changed)


def refresh_notification_message(new_items: int, updated_items: int) -> str:
    parts = []
    if new_items:
        parts.append(f"{new_items} new entr{'y' if new_items == 1 else 'ies'}")
    if updated_items:
        parts.append(f"{updated_items} updated entr{'y' if updated_items == 1 else 'ies'}")
    return "Refresh complete: " + ", ".join(parts) + "." if parts else "No new entries. This feed is up to date."


def refresh_error_details(error: BaseException) -> list[dict[str, Any]]:
    """Capture the exception chain without local variables or absolute server paths."""
    errors = []
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        detail = {"type": type(error).__name__, "message": str(error),
                  "frames": [f"{Path(frame.filename).name}:{frame.lineno} in {frame.name}"
                             for frame in traceback.extract_tb(error.__traceback__)]}
        if isinstance(error, HTTPError):
            detail["http_status"] = error.code
        errors.append(detail)
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return errors


def build_refresh_success_notification(db_path: Path, profile: StoredProfile, *, source_url: str, entry_count: int, new_items: int = 0, updated_items: int = 0) -> Notification:
    return create_notification(
        db_path,
        profile_id=profile.id,
        event_type="refresh",
        severity="info",
        category="success",
        title=f"Refresh succeeded: {profile.feed_title}",
        message=refresh_notification_message(new_items, updated_items),
        source_url=source_url,
        metadata={"entry_count": entry_count, "new_items": new_items, "updated_items": updated_items},
    )


def build_refresh_failure_notification(
    db_path: Path,
    profile: StoredProfile,
    *,
    source_url: str,
    error: BaseException,
) -> Notification:
    category = classify_refresh_error(error)
    return create_notification(
        db_path,
        profile_id=profile.id,
        event_type="refresh",
        severity="error",
        category=category,
        title=f"Refresh failed: {profile.feed_title}",
        message=str(error),
        source_url=source_url,
        metadata={"failure_category": category},
    )


def maybe_send_notification_email(
    db_path: Path,
    profile: StoredProfile,
    notification: Notification,
) -> None:
    if notification.severity == "info" and not profile.notify_on_success:
        return
    if notification.severity == "error" and notification.category not in profile.notify_failure_categories:
        return
    settings = get_app_settings(db_path)
    if not smtp_configured(settings):
        return
    try:
        send_refresh_notification_email(
            settings,
            profile,
            notification=notification,
        )
        mark_notification_emailed(db_path, notification.id)
        log_event(
            logging.INFO,
            "refresh_notification_sent",
            profile_id=profile.id,
            severity=notification.severity,
            category=notification.category,
            smtp_host=settings.smtp_host,
            to_email=settings.smtp_to_email,
        )
    except Exception as exc:
        log_event(
            logging.WARNING,
            "refresh_notification_failed",
            profile_id=profile.id,
            severity=notification.severity,
            category=notification.category,
            smtp_host=settings.smtp_host,
            to_email=settings.smtp_to_email,
            error=str(exc),
        )


def maybe_send_refresh_notification(
    db_path: Path,
    profile: StoredProfile,
    *,
    status: str,
    source_url: str,
    refreshed_at: str,
    entry_count: int = 0,
    new_items: int = 0,
    updated_items: int = 0,
    error_message: str = "",
    report: dict[str, Any] | None = None,
) -> None:
    notification = create_notification(
        db_path,
        profile_id=profile.id,
        event_type="refresh",
        severity="info" if status == "ok" else "error",
        category="success" if status == "ok" else classify_refresh_error(RuntimeError(error_message)),
        title=f"Refresh {'succeeded' if status == 'ok' else 'failed'}: {profile.feed_title}",
        message=(
            refresh_notification_message(new_items, updated_items)
            if status == "ok"
            else error_message
        ),
        source_url=source_url,
        metadata={**(report or {}), "entry_count": entry_count, "new_items": new_items, "updated_items": updated_items, "refreshed_at": refreshed_at},
    )
    try:
        enqueue_push(db_path, profile, notification, status, new_items, updated_items)
    except Exception:
        log_event(logging.ERROR, "push_queue_failed", profile_id=profile.id)
    maybe_send_notification_email(db_path, profile, notification)


def send_refresh_notification_email(
    settings: AppSettings,
    profile: StoredProfile,
    *,
    notification: Notification,
) -> None:
    message = EmailMessage()
    message["Subject"] = f"Nightfeed {notification.title}"
    message["From"] = settings.smtp_from_email
    message["To"] = settings.smtp_to_email
    message.set_content(
        render_refresh_notification_text(
            settings,
            profile,
            notification=notification,
        )
    )
    message.add_alternative(
        render_refresh_notification_html(
            settings,
            profile,
            notification=notification,
        ),
        subtype="html",
    )
    send_smtp_message(settings, message)


def send_test_email(settings: AppSettings) -> None:
    message = EmailMessage()
    message["Subject"] = "Nightfeed SMTP test"
    message["From"] = settings.smtp_from_email
    message["To"] = settings.smtp_to_email
    sent_at = humanize_datetime(utcnow_text())
    message.set_content(
        "\n".join(
            [
                "Nightfeed SMTP test email",
                "",
                "Your SMTP settings are working.",
                f"Sent at: {sent_at}",
                f"SMTP host: {settings.smtp_host}",
                f"Port: {settings.smtp_port}",
                f"STARTTLS: {'Enabled' if settings.smtp_use_tls else 'Disabled'}",
                f"Recipient: {settings.smtp_to_email}",
            ]
        )
    )
    message.add_alternative(render_test_email_html(settings, sent_at=sent_at), subtype="html")
    send_smtp_message(settings, message)


def send_smtp_message(settings: AppSettings, message: EmailMessage) -> None:
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        smtp.ehlo()
        if settings.smtp_use_tls:
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        smtp.login(settings.smtp_username, settings.smtp_password)
        smtp.send_message(message)


def render_test_email_html(settings: AppSettings, *, sent_at: str) -> str:
    detail_rows = [
        ("Status", "SMTP test succeeded"),
        ("Sent at", sent_at),
        ("SMTP host", settings.smtp_host),
        ("Port", str(settings.smtp_port)),
        ("STARTTLS", "Enabled" if settings.smtp_use_tls else "Disabled"),
        ("Recipient", settings.smtp_to_email),
        ("Sender", settings.smtp_from_email),
    ]
    rendered_rows = "".join(
        f"<tr><td style=\"padding:12px 0; color:#64748b; font-size:13px; vertical-align:top;\">{escape(label)}</td>"
        f"<td style=\"padding:12px 0; color:#0f172a; font-size:14px; font-weight:600; vertical-align:top;\">{escape(value)}</td></tr>"
        for label, value in detail_rows
    )
    return (
        "<!doctype html><html><body style=\"margin:0; padding:32px 16px; background:#f8fafc; color:#0f172a; "
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;\">"
        "<div style=\"max-width:680px; margin:0 auto;\">"
        "<div style=\"background:#ffffff; border:1px solid #e2e8f0; border-radius:24px; overflow:hidden; "
        "box-shadow:0 16px 40px rgba(15,23,42,0.08);\">"
        "<div style=\"padding:28px 32px; background:linear-gradient(135deg, #0f172a 0%, #2563eb 100%); color:#ffffff;\">"
        "<div style=\"font-size:12px; letter-spacing:0.14em; text-transform:uppercase; opacity:0.8;\">Nightfeed</div>"
        "<h1 style=\"margin:14px 0 8px; font-size:28px; line-height:1.2;\">SMTP test email delivered</h1>"
        "<p style=\"margin:0; font-size:15px; line-height:1.6; max-width:520px; opacity:0.92;\">Your notification settings are valid and Nightfeed can send email from this environment.</p>"
        "</div><div style=\"padding:28px 32px 32px;\">"
        "<div style=\"display:inline-block; padding:8px 12px; border-radius:999px; background:#dbeafe; color:#1d4ed8; font-size:12px; font-weight:700; letter-spacing:0.04em; text-transform:uppercase;\">SMTP ready</div>"
        "<p style=\"margin:20px 0 24px; color:#334155; font-size:15px; line-height:1.7;\">This is a one-time verification email from your Nightfeed settings page.</p>"
        f"<table style=\"width:100%; border-collapse:collapse;\">{rendered_rows}</table>"
        "<div style=\"margin-top:28px; padding-top:20px; border-top:1px solid #e2e8f0; color:#64748b; font-size:12px; line-height:1.6;\">You can now rely on refresh success and failure emails using this same SMTP configuration.</div>"
        "</div></div></div></body></html>"
    )


def render_refresh_notification_html(
    settings: AppSettings,
    profile: StoredProfile,
    *,
    notification: Notification,
) -> str:
    is_success = notification.severity == "info"
    accent = "#16a34a" if is_success else "#dc2626"
    badge_background = "#dcfce7" if is_success else "#fee2e2"
    badge_text = "#166534" if is_success else "#991b1b"
    headline = "Refresh completed successfully" if is_success else "Refresh failed"
    summary = (
        notification.message
        if is_success
        else "Nightfeed could not refresh this feed. The latest error details are included below."
    )
    feed_url = build_feed_url("https://nightfeed.local", profile.feed_token, settings.public_base_url) if settings.public_base_url else ""
    detail_rows = [
        ("Feed", profile.feed_title),
        ("Status", "Success" if is_success else "Error"),
        ("Refresh time", humanize_datetime(notification.created_at)),
        ("Fetch mode", profile.fetch_mode.upper()),
        ("Source URL", notification.source_url),
        ("Category", FAILURE_NOTIFICATION_LABELS.get(notification.category, notification.category)),
        ("Stored item count", str(profile.item_count)),
    ]
    if feed_url:
        detail_rows.append(("Feed URL", feed_url))
    if not is_success and notification.message:
        detail_rows.append(("Error", notification.message))
    rendered_rows = "".join(
        f"<tr><td style=\"padding:12px 0; color:#64748b; font-size:13px; vertical-align:top;\">{escape(label)}</td>"
        f"<td style=\"padding:12px 0; color:#0f172a; font-size:14px; font-weight:600; vertical-align:top;\">{escape(value)}</td></tr>"
        for label, value in detail_rows
    )
    button_html = (
        f"<a href=\"{escape(feed_url)}\" style=\"display:inline-block; padding:12px 18px; border-radius:999px; "
        f"background:{accent}; color:#ffffff; text-decoration:none; font-weight:600;\">Open feed</a>"
        if feed_url
        else ""
    )
    return (
        "<!doctype html><html><body style=\"margin:0; padding:32px 16px; background:#f8fafc; color:#0f172a; "
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;\">"
        "<div style=\"max-width:680px; margin:0 auto;\">"
        "<div style=\"background:#ffffff; border:1px solid #e2e8f0; border-radius:24px; overflow:hidden; "
        "box-shadow:0 16px 40px rgba(15,23,42,0.08);\">"
        f"<div style=\"padding:28px 32px; background:linear-gradient(135deg, {accent} 0%, #0f172a 100%); color:#ffffff;\">"
        "<div style=\"font-size:12px; letter-spacing:0.14em; text-transform:uppercase; opacity:0.8;\">Nightfeed</div>"
        f"<h1 style=\"margin:14px 0 8px; font-size:28px; line-height:1.2;\">{escape(headline)}</h1>"
        f"<p style=\"margin:0; font-size:15px; line-height:1.6; max-width:520px; opacity:0.92;\">{escape(summary)}</p>"
        "</div><div style=\"padding:28px 32px 32px;\">"
        f"<div style=\"display:inline-block; padding:8px 12px; border-radius:999px; background:{badge_background}; "
        f"color:{badge_text}; font-size:12px; font-weight:700; letter-spacing:0.04em; text-transform:uppercase;\">"
        f"{'Success' if is_success else 'Error'}</div>"
        f"<p style=\"margin:20px 0 24px; color:#334155; font-size:15px; line-height:1.7;\">{escape(profile.feed_title)} "
        f"was refreshed. Email timestamps are shown in UTC.</p>"
        f"<table style=\"width:100%; border-collapse:collapse;\">{rendered_rows}</table>"
        f"<div style=\"margin-top:28px;\">{button_html}</div>"
        "<div style=\"margin-top:28px; padding-top:20px; border-top:1px solid #e2e8f0; color:#64748b; font-size:12px; line-height:1.6;\">"
        "This message was sent automatically by Nightfeed."
        "</div></div></div></div></body></html>"
    )


def render_refresh_notification_text(
    settings: AppSettings,
    profile: StoredProfile,
    *,
    notification: Notification,
) -> str:
    is_success = notification.severity == "info"
    lines = [
        notification.title,
        "",
        f"Feed: {profile.feed_title}",
        f"Status: {'Success' if is_success else 'Error'}",
        f"Refresh time: {humanize_datetime(notification.created_at)}",
        f"Fetch mode: {profile.fetch_mode.upper()}",
        f"Source URL: {notification.source_url}",
        f"Category: {FAILURE_NOTIFICATION_LABELS.get(notification.category, notification.category)}",
        f"Stored item count: {profile.item_count}",
    ]
    if settings.public_base_url:
        lines.append(f"Feed URL: {build_feed_url('https://nightfeed.local', profile.feed_token, settings.public_base_url)}")
    if not is_success and notification.message:
        lines.extend(["", f"Error: {notification.message}"])
    return "\n".join(lines)


def humanize_datetime(value: str | datetime, timezone_name: str = "UTC") -> str:
    if not value:
        return "Never"
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return value

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    tz = load_timezone(timezone_name)
    return dt.astimezone(tz).strftime("%b %d, %Y %I:%M %p %Z")


def humanize_next_refresh(profile: StoredProfile, timezone_name: str = "UTC") -> str:
    if not profile.active:
        return "Disabled"
    if profile.refresh_interval_minutes == 0 and not profile.cron_expression:
        return "Manual only"
    next_refresh_at = get_next_refresh_at(profile)
    if next_refresh_at is None:
        return "Unknown"
    return humanize_datetime(next_refresh_at, timezone_name)


def highlight_xml(xml_payload: str) -> str:
    highlighted_lines: list[str] = []
    for line in xml_payload.splitlines():
        stripped = line.lstrip(" ")
        indent = line[: len(line) - len(stripped)]
        highlighted_indent = indent.replace(" ", "&nbsp;")
        if not stripped:
            highlighted_lines.append("")
            continue
        highlighted_lines.append(highlighted_indent + highlight_xml_line(stripped))
    return "\n".join(highlighted_lines)


def highlight_xml_line(line: str) -> str:
    line = escape(line)
    line = re.sub(
        r'(&lt;/?)([A-Za-z0-9_:\-]+)',
        r'\1<span class="xml-tag-name">\2</span>',
        line,
    )
    line = re.sub(
        r'([A-Za-z_:][-A-Za-z0-9_:.]*)(=)(&quot;.*?&quot;)',
        r'<span class="xml-attr-name">\1</span><span class="xml-punct">\2</span><span class="xml-attr-value">\3</span>',
        line,
    )
    line = re.sub(
        r'(&gt;)([^<][^&]*?|[^<].*?)(?=&lt;/)',
        lambda match: match.group(1) + f'<span class="xml-text">{match.group(2)}</span>',
        line,
    )
    line = re.sub(
        r'(&lt;\?xml)(.*?)(\?&gt;)',
        r'<span class="xml-prolog">\1\2\3</span>',
        line,
    )
    return line


app = None


def validate_cron(raw: str) -> str:
    expression = raw.strip()
    if expression:
        if len(expression.split()) != 5 or not croniter.is_valid(expression):
            raise ValueError("Cron schedule needs five valid fields: minute hour day month weekday.")
        try:
            croniter(expression, datetime.now(timezone.utc)).get_next(datetime)
        except ValueError as exc:
            raise ValueError("Cron schedule has no reachable run date.") from exc
    return expression


def parse_priority(raw: str) -> int:
    try:
        value = int(raw)
    except (ValueError, TypeError):
        raise ValueError("Priority must be an integer from 0 to 100.")
    if not 0 <= value <= 100:
        raise ValueError("Priority must be an integer from 0 to 100.")
    return value


def pagination_page(total: int) -> int:
    return min(max(1, parse_int_or_default(request.args.get("page", "1"), 1)), max(1, (total + 24) // 25))


def refresh_result_message(changes: dict[str, int]) -> str:
    parts = []
    for key, label in (("new_items", "new"), ("updated_items", "updated")):
        count = changes[key]
        if count:
            parts.append(f"{count} {label} {'item' if count == 1 else 'items'}")
    return "Refresh complete: " + ", ".join(parts) + "." if parts else "Already up to date."
