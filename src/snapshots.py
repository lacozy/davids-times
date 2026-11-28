from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Optional
from urllib.parse import urlparse

import feedparser
import requests

from .fetcher import FeedCandidate
from .models import Article, SectionSnapshot, SnapshotColumn, SnapshotItem

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": "davids-times-kindle/1.0 (+https://github.com/lacozy/davids-times)",
    "Accept": "application/json, application/xml, text/xml, */*",
}


def _clean_title(text: str, max_len: int = 92) -> str:
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if len(t) > max_len:
        t = t[: max_len - 1].rsplit(" ", 1)[0].rstrip(",;:-") + "…"
    return t


def _domain_of(url: str) -> str:
    if not url:
        return ""
    try:
        host = urlparse(url).netloc.lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def fetch_hn_snapshot(count: int = 6, timeout: int = 10) -> list[SnapshotItem]:
    """Fetch top Hacker News front-page titles, points, comments, and domains (zero API key)."""
    try:
        resp = requests.get("https://hacker-news.firebaseio.com/v0/topstories.json", timeout=timeout)
        resp.raise_for_status()
        story_ids = resp.json()[: count + 12]
    except Exception as exc:
        logger.debug("HN snapshot fetch failed: %s", exc)
        return []

    def _get(rank: int, sid: int) -> Optional[tuple[int, SnapshotItem]]:
        try:
            r = requests.get(f"https://hacker-news.firebaseio.com/v0/item/{sid}.json", timeout=6)
            if r.status_code != 200:
                return None
            it = r.json()
            if not it or it.get("type") != "story" or it.get("dead") or it.get("deleted"):
                return None
            title = _clean_title(it.get("title") or "")
            if not title:
                return None
            pts = int(it.get("score") or 0)
            cmts = int(it.get("descendants") or 0)
            dom = _domain_of(it.get("url") or "")
            meta_parts = [f"{pts} pts", f"{cmts} cmts"]
            if dom:
                meta_parts.append(dom)
            return rank, SnapshotItem(title=title, meta=" · ".join(meta_parts))
        except Exception:
            return None

    rows: list[tuple[int, SnapshotItem]] = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        futs = [pool.submit(_get, i, sid) for i, sid in enumerate(story_ids)]
        for fut in as_completed(futs):
            res = fut.result()
            if res:
                rows.append(res)

    rows.sort(key=lambda x: x[0])
    return [item for _, item in rows[:count]]


def fetch_lobsters_snapshot(count: int = 6, timeout: int = 10) -> list[SnapshotItem]:
    """Fetch top Lobste.rs front-page titles, scores, comments, and tags (official JSON API)."""
    try:
        resp = requests.get("https://lobste.rs/hottest.json", headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        items: list[SnapshotItem] = []
        for entry in resp.json()[:count]:
            title = _clean_title(entry.get("title") or "")
            if not title:
                continue
            pts = int(entry.get("score") or 0)
            cmts = int(entry.get("comment_count") or 0)
            tags = ", ".join((entry.get("tags") or [])[:2])
            meta_parts = [f"{pts} pts", f"{cmts} cmts"]
            if tags:
                meta_parts.append(tags)
            items.append(SnapshotItem(title=title, meta=" · ".join(meta_parts)))
        return items
    except Exception as exc:
        logger.debug("Lobste.rs snapshot fetch failed: %s", exc)
        return []


def fetch_subreddit_snapshot(subreddit: str, count: int = 5, timeout: int = 8) -> list[SnapshotItem]:
    """Best-effort fetch of top daily titles from a subreddit's public RSS feed (gracefully empty if 429/403)."""
    urls = [
        f"https://www.reddit.com/r/{subreddit}/top/.rss?t=day",
        f"https://www.reddit.com/r/{subreddit}/hot/.rss",
    ]
    for url in urls:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            if resp.status_code != 200:
                continue
            parsed = feedparser.parse(resp.content)
            items: list[SnapshotItem] = []
            for entry in parsed.entries[:count]:
                title = _clean_title(getattr(entry, "title", ""))
                if title:
                    items.append(SnapshotItem(title=title, meta=f"r/{subreddit}"))
            if items:
                return items
        except Exception:
            continue
    return []


def build_section_snapshots(
    config: dict[str, Any],
    articles_by_section: dict[str, list[Article]],
    runner_ups: list[FeedCandidate],
) -> dict[str, SectionSnapshot]:
    """Build crisp title-only community pulse snapshots for Software & CS and Gaming."""
    snap_cfg = config.get("snapshots", {})
    if not snap_cfg.get("enabled", True):
        return {}

    hn_count = int(snap_cfg.get("hn_count", 6))
    lobsters_count = int(snap_cfg.get("lobsters_count", 6))
    gaming_count = int(snap_cfg.get("gaming_wire_count", 6))

    with ThreadPoolExecutor(max_workers=6) as pool:
        hn_fut = pool.submit(fetch_hn_snapshot, hn_count)
        lob_fut = pool.submit(fetch_lobsters_snapshot, lobsters_count)
        rgames_fut = pool.submit(fetch_subreddit_snapshot, "Games", 5)
        rgaming_fut = pool.submit(fetch_subreddit_snapshot, "gaming", 5)

        hn_items = hn_fut.result() or []
        lob_items = lob_fut.result() or []
        rgames_items = rgames_fut.result() or []
        rgaming_items = rgaming_fut.result() or []

    snapshots: dict[str, SectionSnapshot] = {}

    # 1. Software & CS: Hacker News + Lobste.rs top thread titles
    dev_cols: list[SnapshotColumn] = []
    if hn_items:
        dev_cols.append(SnapshotColumn(title="Hacker News", subtitle="Front Page", items=hn_items))
    if lob_items:
        dev_cols.append(SnapshotColumn(title="Lobste.rs", subtitle="Hottest Threads", items=lob_items))
    if dev_cols:
        snapshots["software_cs"] = SectionSnapshot(
            banner_title="Developer Pulse · Top Threads",
            banner_sub="Titles trending across Hacker News & Lobste.rs",
            columns=dev_cols,
        )

    # 2. Gaming: r/Games & r/gaming titles (when reachable) + diverse Gaming Wire rapid headline scan
    printed_gaming_titles = {a.title.lower() for a in articles_by_section.get("gaming", [])}
    wire_items: list[SnapshotItem] = []
    src_counts: dict[str, int] = {}
    for cand in runner_ups:
        if cand.section_id != "gaming":
            continue
        if cand.title.lower() in printed_gaming_titles:
            continue
        if src_counts.get(cand.source, 0) >= 2:
            continue
        src_counts[cand.source] = src_counts.get(cand.source, 0) + 1
        wire_items.append(SnapshotItem(title=_clean_title(cand.title), meta=cand.source))
        if len(wire_items) >= gaming_count:
            break
    # Backfill if strict source diversity left fewer than requested
    if len(wire_items) < gaming_count:
        existing_t = {w.title for w in wire_items}
        for cand in runner_ups:
            if cand.section_id != "gaming" or cand.title.lower() in printed_gaming_titles:
                continue
            ct = _clean_title(cand.title)
            if ct in existing_t:
                continue
            wire_items.append(SnapshotItem(title=ct, meta=cand.source))
            existing_t.add(ct)
            if len(wire_items) >= gaming_count:
                break

    gaming_cols: list[SnapshotColumn] = []
    reddit_combined = (rgames_items + rgaming_items)[:6]
    if reddit_combined:
        gaming_cols.append(SnapshotColumn(title="r/Games & r/gaming", subtitle="Top Today", items=reddit_combined, start_index=1))
        if wire_items:
            gaming_cols.append(SnapshotColumn(title="Gaming Wire", subtitle="More Headlines", items=wire_items[:6], start_index=1))
    elif wire_items:
        mid = (len(wire_items) + 1) // 2
        gaming_cols.append(SnapshotColumn(title="Gaming Wire", subtitle="Also Trending", items=wire_items[:mid], start_index=1))
        if wire_items[mid:]:
            gaming_cols.append(SnapshotColumn(title="Gaming Wire (Cont.)", subtitle="Multi-Outlet", items=wire_items[mid:], start_index=mid + 1))

    if gaming_cols:
        snapshots["gaming"] = SectionSnapshot(
            banner_title="Gaming Pulse · Quick Headlines",
            banner_sub="Top titles making the rounds today",
            columns=gaming_cols,
        )

    return snapshots
