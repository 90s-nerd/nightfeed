"""Find the lists of links on a page, so a site can be followed without writing selectors.

Page content is untrusted: it only ever becomes selectors that are built from checked names, then
goes through the same extraction, link rules and size limits as a feed that was set up by hand.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
import re
from statistics import median
import time
from typing import Any
from urllib.parse import urljoin, urlparse

MAX_LISTS = 3
MAX_LINKS = 3000
MAX_GROUP = 120  # The start of a long list says enough about the rest.
MAX_GROUPS = 20
MAX_ENTRIES = 100  # The most one extraction returns.
MAX_MARKUP = 1_200_000
MAX_DEPTH = 300  # Thousands of unclosed tags nest inside each other, and every step up or down then costs too much.
TIME_LIMIT = 8.0
SKIP = ("nav", "header", "footer", "aside", "form", "script", "style", "noscript", "template")
NAME = re.compile(r"[A-Za-z][A-Za-z_-]*[A-Za-z]")
SEGMENT = re.compile(r"[A-Za-z][A-Za-z_-]{1,40}")
SIDE_PAGES = {"tag", "tags", "category", "categories", "author", "authors", "user", "users", "profile", "member", "members", "login", "register", "page", "search"}
WEAK_TITLE = re.compile(r"(read|learn|see|view|show) more|more|details|download|link|comments?|\d+( comments?)?|reply|open", re.IGNORECASE)

BULKY_TAG = re.compile(r"<(/?)(script|style|svg)(?=[\s/>])", re.IGNORECASE)
NUMBERS = re.compile(r"[\d.,\s]+[kKmM]?")


@dataclass
class FoundList:
    config: Any
    entries: list[Any]
    score: float


def without_scripts(html: str) -> str:
    """Drop script, style and svg blocks in one pass, so broken markup can't make the work grow with its square."""
    tags = list(BULKY_TAG.finditer(html))
    last_close = {tag[2].lower(): tag.start() for tag in tags if tag[1]}
    kept, position, inside = [], 0, ""
    for tag in tags:
        name = tag[2].lower()
        if not inside:
            # A block that never closes is left alone.
            if not tag[1] and last_close.get(name, -1) > tag.start():
                kept.append(html[position:tag.start()])
                inside = name
        elif tag[1] and name == inside:
            end = html.find(">", tag.end())
            if end < 0:
                return "".join(kept)
            position, inside = end + 1, ""
    return "".join(kept) + html[position:]


def too_deep(soup: Any) -> bool:
    depth = {id(soup): 0}
    for tag in soup.find_all(True):
        level = depth[id(tag)] = depth[id(tag.parent)] + 1
        if level > MAX_DEPTH:
            return True
    return False


def text_of(node: Any) -> str:
    return " ".join(node.get_text(" ", strip=True).split())


def weak(title: str) -> bool:
    """A link text that doesn't name anything by itself, such as "Read more" or "[1080p - 3GB]"."""
    return len(title) < 4 or title.startswith(("[", "(")) or bool(WEAK_TITLE.fullmatch(title.strip(" .…»→>")))


def classes(node: Any) -> list[str]:
    # Generated names such as css-1x2y3z or post-4821 change between visits or items.
    return [name for name in (node.get("class") or []) if NAME.fullmatch(name) and len(name) < 40]


def simple_selector(nodes: list[Any]) -> str:
    shared = set.intersection(*(set(classes(node)) for node in nodes))
    return nodes[0].name + "".join(f".{name}" for name in classes(nodes[0]) if name in shared)


def items_for(group: list[tuple[Any, str]]) -> list[Any]:
    """Climb from each link to the largest block that still holds only its own address from the list."""
    held: dict[int, set[str]] = {}
    for link, address in group:
        for parent in link.parents:
            held.setdefault(id(parent), set()).add(address)
    items = {}
    for link, _ in group:
        item = link
        for parent in link.parents:
            if parent.name in {"body", "main", "html", "[document]", "table", "tbody", "ul", "ol"} or len(held[id(parent)]) > 1:
                break
            item = parent
        items[id(item)] = item
    return list(items.values())


def containers(items: list[Any]) -> list[str]:
    """Selectors for named blocks around every item, closest first."""
    found = []
    shared = set.intersection(*({id(parent) for parent in item.parents} for item in items))
    for parent in items[0].parents:
        if parent.name in {"html", "[document]"}:
            break
        if id(parent) not in shared:
            continue
        if parent.name in {"main", "article"}:
            found.append(parent.name)
        if NAME.fullmatch(parent.get("id") or ""):
            found.append("#" + parent["id"])
        elif classes(parent):
            found.append(parent.name + "." + classes(parent)[0])
        elif parent.name in {"ul", "ol", "tbody"}:
            found.append(parent.name)
    return list(dict.fromkeys(found))[:4]


def shape(link: Any) -> tuple[str, ...]:
    path = [link.name + "." + ".".join(sorted(classes(link)))]
    for parent in list(link.parents)[:4]:
        path.append(parent.name + "." + ".".join(sorted(classes(parent))))
    return tuple(path)


def page_name(soup: Any, address: str) -> str:
    """A short name for the feed, from the page's own title."""
    site = soup.select_one('meta[property="og:site_name"]')
    title = text_of(soup.title) if soup.title else ""
    parts = [part.strip() for part in re.split(r"\s+[|–—·»-]\s+", title) if part.strip() and not re.fullmatch(r"page \d+", part.strip(), re.IGNORECASE)]
    name = parts[0] if parts else str(site.get("content") or "").strip() if site else ""
    return (name or urlparse(address).netloc.removeprefix("www."))[:80]


def find_lists(document: Any, base: Any, extract: Any) -> list[FoundList]:
    """Return the most likely lists on the page, best first. ``extract`` checks each one with the real rules.

    One small web worker serves the whole app, so a large page is sampled and the search stops at a time limit.
    """
    deadline = time.monotonic() + TIME_LIMIT
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(without_scripts(document.html)[:MAX_MARKUP], "html.parser")
    if too_deep(soup):
        return []
    source = urlparse(document.final_url)
    base = replace(base, source_url=document.final_url, feed_title=base.feed_title or page_name(soup, document.final_url))
    here = document.final_url.split("#")[0].rstrip("/")
    links = []
    texts: dict[int, str] = {}
    for link in soup.find_all("a", href=True):
        if len(links) == MAX_LINKS or time.monotonic() > deadline:
            break
        try:
            address = urljoin(document.final_url, str(link["href"]).strip()).split("#")[0]
            target = urlparse(address)
        except ValueError:
            continue
        if target.scheme not in {"http", "https"} or target.netloc != source.netloc or address.rstrip("/") == here or target.path in {"", "/"}:
            continue
        if link.find_parent(SKIP) or link.find_parent(attrs={"role": "navigation"}):
            continue
        links.append((link, address))
        texts[id(link)] = text_of(link)

    # The same markup repeated, or the same kind of address repeated, is a possible list.
    groups: dict[tuple[str, Any], list[tuple[Any, str]]] = {}

    def add(key: tuple[str, Any], link: Any, address: str) -> None:
        group = groups.setdefault(key, [])
        if len(group) < MAX_GROUP:
            group.append((link, address))

    for link, address in links:
        segments = [part for part in urlparse(address).path.split("/") if part]
        add(("shape", shape(link)), link, address)
        prefix = []
        for part in segments[:-1][:2]:
            if not SEGMENT.fullmatch(part):
                break
            prefix.append(part)
        if prefix:
            add(("path", "/" + "/".join(prefix) + "/"), link, address)

    # Repeated blocks that hold several links each, such as a title and its category. The heading names the block, or else the longest text.
    inside: dict[int, tuple[Any, list[tuple[Any, str]]]] = {}
    for link, address in links:
        for parent in list(link.parents)[:6]:
            if parent.name in {"article", "li", "tr", "section", "div", "p"}:
                inside.setdefault(id(parent), (parent, []))[1].append((link, address))
    for block, held in inside.values():
        link, address = max(held, key=lambda row: (bool(row[0].find_parent(["h1", "h2", "h3", "h4"])), len(texts[id(row[0])])))
        add(("block", (id(block.parent), block.name, *sorted(classes(block)))), link, address)

    def rate(group: list[tuple[Any, str]]) -> float:
        titles: dict[str, str] = {}
        for link, address in group:
            titles[address] = max(titles.get(address, ""), texts[id(link)], key=len)
        if len(titles) < 3:
            return 0
        length = min(median(len(title) for title in titles.values()), 60)
        score = min(len(titles), 25) * max(4, length)
        if sum(NUMBERS.fullmatch(title) is not None for title in titles.values()) > len(titles) / 2:
            return 0
        if sum(bool(link.find_parent(["h1", "h2", "h3", "h4"]) or link.find(["h1", "h2", "h3", "h4"])) for link, _ in group) > len(group) / 2:
            score = min(len(titles), 25) * max(10, length) * 4
        elif any(link.find_parent(["main", "article"]) for link, _ in group):
            score *= 1.5
        # Tags, people and filtered copies of this same page sit beside the items; they are not the items.
        side = sum(bool(SIDE_PAGES & {part.lower() for part in urlparse(address).path.split("/")}) or urlparse(address).path == source.path for _, address in group)
        return score * (.15 if side > len(group) / 2 else 1)

    ranked = sorted(((rate(group), key, group) for key, group in groups.items()), key=lambda row: row[0], reverse=True)
    checked: list[FoundList] = []
    found: list[FoundList] = []
    for score, (kind, key), group in ranked[:MAX_GROUPS]:
        if not score or time.monotonic() > deadline:
            break
        wanted = {address for _, address in group}
        configs = []
        if kind == "path":
            configs.append((f"a[href*='{key}']", ":scope", ":scope"))
        # One link can name several nested blocks, so look its block up by the parent in the key.
        items = [next(parent for parent in link.parents if id(parent.parent) == key[0]) for link, _ in group] if kind == "block" else items_for(group)
        if len({item.name for item in items}) == 1:
            own = simple_selector(items)
            scopes = containers(items)
            selectors = [own] if "." in own else []
            selectors += [f"{scope} {own}" for scope in scopes] + [f"{scope} > {own}" for scope in scopes[:1]] + [own]
            is_link = items[0].name == "a"
            anchor = ":scope" if is_link else simple_selector([link for link, _ in group])
            heading = next((tag for tag in ("h1", "h2", "h3", "h4", "h5") if all(item.find(tag) for item in items)), "")
            weak_text = sum(weak(texts[id(link)]) for link, _ in group) > len(group) * .2
            if kind == "block" and "." not in anchor:
                # Links that look alike are told apart by their place, which must be the same in every block.
                places = {len(link.find_previous_siblings("a")) + 1 for link, _ in group}
                anchor = f"a:nth-of-type({places.pop()})" if len(places) == 1 else "a[href]"
            title = heading or (":scope" if weak_text else anchor)
            if heading and all(item.select_one(f"{heading} a[href]") for item in items):
                anchor = f"{heading} a"
                if not weak_text:
                    title = anchor
            configs += [(selector, title, anchor) for selector in dict.fromkeys(selectors)]
        best = None
        for item, title, link in configs:
            if time.monotonic() > deadline or best is not None and best[0] > .98:
                break
            config = replace(base, item_selector=item, title_selector=title, link_selector=link)
            try:
                entries = extract(replace(config, max_items=MAX_ENTRIES), document=document, soup=soup)
            except (ValueError, RuntimeError):
                continue
            got = {entry.link.split("#")[0] for entry in entries}
            titles = Counter(entry.title for entry in entries)
            if len(got) < 3 or sum(weak(entry.title) for entry in entries) > len(entries) / 2:
                continue
            hit = len(got & wanted)
            fit = 2 * hit / (len(got) + min(len(wanted), MAX_ENTRIES)) * len(titles) / len(entries)
            if best is None or fit > best[0] + .02:
                best = (fit, config, entries)
        if best is not None and best[0] >= .5:
            # A tidy match beats a bigger group that only partly fits its selectors.
            checked.append(FoundList(best[1], best[2], score * best[0] ** 2))
    for item in sorted(checked, key=lambda item: item.score, reverse=True):
        addresses = {entry.link for entry in item.entries}
        names = {entry.title for entry in item.entries}
        if any(len(names & {entry.title for entry in other.entries}) > len(names) / 2 or len(addresses & {entry.link for entry in other.entries}) > .5 * min(len(addresses), len(other.entries)) for other in found):
            continue
        found.append(replace(item, entries=item.entries[: base.max_items]))
        if len(found) == MAX_LISTS:
            break
    return found
