"""Read the RSS or Atom feed a site publishes.

A feed is turned into a small HTML page, so selectors, filters, link rules and previews work on it like on any other page.
"""
from __future__ import annotations

from dataclasses import replace
from html import escape
import re
from typing import Any
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

FEED_TYPES = {"application/rss+xml", "application/atom+xml", "application/rdf+xml", "application/xml", "text/xml"}
SELECTORS = dict(item_selector="article.feed-entry", title_selector="h2 a", link_selector="h2 a")
MEDIUM_PAGE = re.compile(r"/(@[\w.-]+|tag/[\w-]+|[\w-]+(/tagged/[\w-]+)?)/?")
MEDIUM_OWN_PAGES = {"about", "business", "creators", "explore-topics", "feed", "jobs", "me", "membership", "new-story", "plans", "search", "tag", "topics"}


def local_name(node: Any) -> str:
    return node.tag.rpartition("}")[2].lower() if isinstance(node.tag, str) else ""


def child(node: Any, *names: str) -> Any:
    return next((found for name in names for found in node if local_name(found) == name), None)


def plain(node: Any) -> str:
    """Feed titles and summaries often hold HTML inside their text."""
    from bs4 import BeautifulSoup

    text = "".join(node.itertext()) if node is not None else ""
    if "<" in text or "&" in text:
        text = BeautifulSoup(text, "html.parser").get_text(" ")
    return " ".join(text.split())


def entry_link(node: Any) -> str:
    links = [found for found in node if local_name(found) == "link"]
    for link in links:
        if link.get("href") and link.get("rel", "alternate") == "alternate":
            return link.get("href").strip()
        if (link.text or "").strip():
            return link.text.strip()
    guid = child(node, "guid")
    if guid is not None and guid.get("isPermaLink", "true") == "true" and (guid.text or "").strip().startswith(("http://", "https://")):
        return guid.text.strip()
    return ""


def feed_to_html(data: bytes) -> str | None:
    """Return the feed as an HTML list, or None when the document isn't a feed."""
    # Feeds never need their own entities, and nested ones can grow without limit.
    if b"<!ENTITY" in data.replace(b"\0", b""):
        return None
    try:
        root = ET.fromstring(data.lstrip())
    except (ET.ParseError, ValueError, LookupError):
        return None
    if local_name(root) not in {"rss", "rdf", "feed"}:
        return None
    channel = child(root, "channel")
    head = root if channel is None else channel
    entries = [node for node in root.iter() if local_name(node) in {"item", "entry"}]
    rows = []
    for node in entries:
        title, link = plain(child(node, "title")), entry_link(node)
        if not link:
            continue
        summary = plain(child(node, "description", "summary"))[:500]
        rows.append(f'<article class="feed-entry"><h2><a href="{escape(link)}">{escape(title or link)}</a></h2><p>{escape(summary)}</p></article>')
    return f"<!doctype html><title>{escape(plain(child(head, 'title')))}</title><main>{''.join(rows)}</main>"


def known_feed(address: str) -> str:
    """Return the feed for a page whose site refuses automatic visits but documents a feed for them, or ""."""
    page = urlparse(address)
    host = page.netloc.lower().removeprefix("www.")
    if host == "medium.com" and MEDIUM_PAGE.fullmatch(page.path) and page.path.strip("/") not in MEDIUM_OWN_PAGES:
        return "https://medium.com/feed" + page.path.rstrip("/")
    if re.fullmatch(r"[\w-]+\.medium\.com", host) and page.path in {"", "/"} and host.split(".")[0] not in {"help", "policy", "blog"}:
        return f"https://{host}/feed"
    return ""


def feed_list(document: Any, base: Any, extract: Any) -> Any:
    """Return the entries of a fetched feed as a list that can be followed."""
    from bs4 import BeautifulSoup
    from .feed_finder import FoundList, page_name

    name = page_name(BeautifulSoup(document.html, "html.parser"), document.final_url)
    config = replace(base, source_url=document.final_url, feed_title=name, **SELECTORS)
    return FoundList(config, extract(config, document=document), 0)
