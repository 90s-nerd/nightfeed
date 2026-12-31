"""Decide which stored items are about the same title.

Release posts repeat one title per language, quality and feed. They share a key built
from the name, year and season. Any other title is only grouped when its wording is the same.
"""
from functools import lru_cache
import re
import sqlite3
import unicodedata
from urllib.parse import unquote, urlsplit

LANGUAGES = (
    "tamil|telugu|hindi|malayalam|kannada|english|bengali|marathi|punjabi|gujarati|"
    "korean|japanese|chinese|french|spanish|german|italian|tam|tel|hin|mal|kan|eng"
)
QUALITY = r"(?:\d{3,4}p|4k|uhd|hd|hdrip|web-?dl|web-?rip|blu-?ray|brrip|dvdrip|hdtv|x26[45]|hevc)"
QUALITY_TAG = re.compile(rf"\b{QUALITY}\b", re.I)
# Plain "HD" or "4K" also appears in ordinary headlines, so it does not mark a release.
RELEASE = re.compile(r"\b(?:\d{3,4}p|web-?dl|web-?rip|hdrip|brrip|dvdrip|x26[45]|hevc)\b", re.I)
LANGUAGE_TAG = re.compile(rf"\b(?:(?:{LANGUAGES})\b[\s+,&/-]*)+(?={QUALITY}\b)", re.I)
BRACKET_YEAR = re.compile(r"[(\[]\s*((?:19|20)\d\d)\s*[)\]]")
YEAR = re.compile(r"\b((?:19|20)\d\d)\b")
SEASON = re.compile(r"\b(?:s|season\s*)(\d{1,2})(?=\b|\s*e)", re.I)


def _words(text: str) -> list[str]:
    text = "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not "\u0300" <= c <= "\u036f")
    return "".join(c if unicodedata.category(c)[0] in "LNM" else " " for c in text).split()


def _release_key(text: str) -> str | None:
    """Key for a release post, or None when the text holds no name."""
    quality = QUALITY_TAG.search(text)
    end = quality.start() if quality else len(text)
    year = BRACKET_YEAR.search(text)
    if year is None:
        # The last year before the quality is the release year: "Blade Runner 2049 2017 1080p".
        year = next((m for m in reversed(list(YEAR.finditer(text, 0, end))) if _words(text[:m.start()])), None)
    season = SEASON.search(text)
    cuts = [end] + [m.start() for m in (year, season, LANGUAGE_TAG.search(text)) if m]
    # Joined, because sites and their links write "G.O.A.T" and "D'eux" in different ways.
    name = "".join(_words(text[:min(cuts)]))
    if not name:
        return None
    return f"release:{name}:{year.group(1) if year else ''}:{int(season.group(1)) if season else ''}"


def _link_text(link: str) -> str:
    parts = urlsplit(link)
    segments = [part for part in f"{parts.path}/{parts.query}".split("/") if part]
    return re.sub(r"[-_+]+", " ", re.sub(r"^\d+-", "", unquote(segments[-1]))) if segments else ""


@lru_cache(maxsize=20000)
def group_key(title: str, link: str) -> str:
    """Items with equal keys belong together. An item without a usable name stays on its own."""
    if RELEASE.search(title):
        key = _release_key(title)
        if key is None:
            # The title is only quality and size, but the link usually still spells the name.
            text = _link_text(link)
            key = _release_key(text) if YEAR.search(text) or RELEASE.search(text) else None
        return key or f"link:{link}"
    words = _words(title)
    # One word, such as "Download", says too little to join items.
    return "title:" + " ".join(words) if len(words) > 1 else f"link:{link}"


def register(conn: sqlite3.Connection) -> None:
    conn.create_function("topic_group", 2, group_key, deterministic=True)
