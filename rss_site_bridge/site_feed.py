"""Read the RSS or Atom feed a site publishes.

A feed is turned into a small HTML page, so selectors, filters, link rules and previews work on it like on any other page.
"""
from __future__ import annotations

from dataclasses import replace
from html import escape
import re
from typing import Any
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

FEED_TYPES = {"application/rss+xml", "application/atom+xml", "application/rdf+xml", "application/xml", "text/xml"}
SELECTORS = dict(item_selector="article.feed-entry", title_selector="h2 a", link_selector="h2 a")
TRACKING = re.compile(r"source|ref|fbclid|gclid|utm_\w+")
MAX_ADVERTISED = 3
NEWEST = 3  # This many of the newest entries must be on the page, or the feed covers something else.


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


def advertised_feeds(document: Any) -> list[str]:
    """Return the feeds a page names in its own markup. Only its own host counts, because the page chooses the addresses."""
    from bs4 import BeautifulSoup
    from .feed_finder import MAX_MARKUP, without_scripts

    found = []
    for link in BeautifulSoup(without_scripts(document.html)[:MAX_MARKUP], "html.parser").find_all("link", href=True):
        kind = str(link.get("type") or "").split(";")[0].strip().lower()
        if "alternate" not in [name.lower() for name in link.get("rel") or []] or kind not in {"application/rss+xml", "application/atom+xml"}:
            continue
        try:
            address = urljoin(document.final_url, str(link["href"]).strip())
            target = urlparse(address)
        except ValueError:
            continue
        if target.scheme in {"http", "https"} and target.netloc == urlparse(document.final_url).netloc and address not in found:
            found.append(address)
    return found[:MAX_ADVERTISED]


def usual_feeds(address: str) -> list[str]:
    """Return where sites usually keep the feed for a page, for when the page itself can't be read.

    Each one belongs to this page. A feed for the whole site is only tried for the front page.
    """
    page = urlparse(address)
    if any(not TRACKING.fullmatch(part.split("=")[0]) for part in page.query.split("&") if part):
        return []  # The query picks what the page shows, and a feed address wouldn't carry it.
    path = page.path.rstrip("/")
    paths = [f"{path}/feed", f"/feed{path}", f"{path}.rss", f"{path}/rss"] if path else ["/feed", "/rss", "/feed.xml", "/rss.xml", "/atom.xml", "/index.xml"]
    return [f"{page.scheme}://{page.netloc}{item}" for item in paths]


def comparable(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def matching(document: Any) -> Any:
    """Return a check for feeds that list what the page lists. A page often names feeds for the whole site or for comments too."""
    from bs4 import BeautifulSoup
    from .feed_finder import MAX_MARKUP, without_scripts

    soup = BeautifulSoup(without_scripts(document.html)[:MAX_MARKUP], "html.parser")
    titles = {comparable(node.get_text(" ")) for node in soup.find_all(["a", "h1", "h2", "h3", "h4"])}
    return lambda found: all(comparable(entry.title) in titles for entry in found.entries[:NEWEST])


def first_feed(addresses: list[str], base: Any, fetch: Any, extract: Any, accept: Any = None) -> Any:
    """Return the first address that holds a feed with entries, as a list that can be followed."""
    for address in addresses:
        try:
            document = fetch(address, "http")
            if document.is_feed:
                found = feed_list(document, base, extract)
                if found.entries and (accept is None or accept(found)):
                    return found
        except (ValueError, RuntimeError) as exc:
            if "connection error" in str(exc).lower():
                return None  # A host that doesn't answer isn't asked again.
        except OSError:
            return None
    return None


def feed_list(document: Any, base: Any, extract: Any) -> Any:
    """Return the entries of a fetched feed as a list that can be followed."""
    from bs4 import BeautifulSoup
    from .feed_finder import FoundList, page_name

    name = page_name(BeautifulSoup(document.html, "html.parser"), document.final_url)
    config = replace(base, source_url=document.final_url, feed_title=name, **SELECTORS)
    return FoundList(config, extract(config, document=document), 0)
