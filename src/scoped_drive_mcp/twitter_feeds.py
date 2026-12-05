"""Feed auto-poster for X (Twitter): RSS/Atom feeds and GitHub Releases.

A person configures sources and a post template in the dashboard. On `/internal/sweep`
(or an on-demand run from the dashboard), Bot RBAC fetches each enabled source, dedupes
items against seen IDs, renders the template safely (<= 280 chars), and queues new items
into the approval queue (`DraftQueue`).

Per-source `auto_approve` is OFF by default and requires explicit opt-in; even when opted
in, it only publishes directly if the deployment allows posting (`TWITTER_ALLOW_POST=1`)
and the person's X token carries `tweet.write`, falling back to the draft queue otherwise.
"""

from __future__ import annotations

import ipaddress
import json
import re
import secrets
import socket
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

import defusedxml.ElementTree as ET
import httpx

from .store import TWITTER_FEEDS_KEY, TWITTER_FEEDS_SEEN_KEY, KeyValueStore, utc_now
from .twitter_drafts import MAX_DRAFT_CHARS, DraftQueue

FEED_RSS = "rss"
FEED_GITHUB = "github_releases"
FEED_KINDS = frozenset({FEED_RSS, FEED_GITHUB})

DEFAULT_TEMPLATE = "{title} {link}"
MAX_FEEDS = 25
MAX_SEEN_PER_FEED = 500
MAX_FEED_BYTES = 512 * 1024
MAX_ITEMS_PER_POLL = 5

_GITHUB_REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_ATOM_NS = "{http://www.w3.org/2005/Atom}"


def is_safe_public_url(raw: str) -> tuple[bool, str]:
    """Validate that `raw` is an http(s) URL pointing to a public host (SSRF guard)."""
    try:
        parts = urlsplit(raw.strip())
    except ValueError:
        return False, "Invalid URL."
    if parts.scheme not in ("http", "https"):
        return False, "URL must start with https:// or http://."
    host = (parts.hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain"):
        return False, "Localhost URLs are not allowed."
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if not ip.is_global:
            return False, "Private or reserved IP addresses are not allowed."
        return True, ""
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
    except OSError:
        return False, f"Could not resolve host {host}."
    for info in infos:
        addr = info[4][0]
        try:
            resolved = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if not resolved.is_global:
            return False, "Host resolves to a private or reserved IP address."
    return True, ""


def normalize_github_repo(raw: str) -> str | None:
    """Extract `owner/repo` from `owner/repo` or a `https://github.com/owner/repo` URL."""
    text = raw.strip().rstrip("/")
    if text.lower().startswith(("https://github.com/", "http://github.com/")):
        parts = urlsplit(text)
        segs = [s for s in parts.path.split("/") if s]
        if len(segs) >= 2:
            text = f"{segs[0]}/{segs[1]}"
    if text.endswith(".git"):
        text = text[:-4]
    return text if _GITHUB_REPO.fullmatch(text) else None


@dataclass(frozen=True)
class FeedItem:
    item_id: str
    title: str
    link: str
    summary: str = ""
    tag: str = ""
    repo: str = ""


@dataclass(frozen=True)
class FeedSource:
    id: str
    name: str
    kind: str  # rss | github_releases
    target: str  # RSS/Atom URL or GitHub owner/repo
    template: str
    auto_approve: bool = False
    enabled: bool = True
    created_at: str = ""
    last_checked_at: str | None = None
    last_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> FeedSource | None:
        if not isinstance(raw, dict):
            return None
        fid = raw.get("id")
        kind = raw.get("kind")
        target = raw.get("target")
        if (
            not isinstance(fid, str)
            or not fid
            or kind not in FEED_KINDS
            or not isinstance(target, str)
            or not target
        ):
            return None
        return cls(
            id=fid,
            name=str(raw.get("name") or target)[:100],
            kind=kind,
            target=target[:500],
            template=str(raw.get("template") or DEFAULT_TEMPLATE)[:280],
            auto_approve=bool(raw.get("auto_approve")),
            enabled=bool(raw.get("enabled", True)),
            created_at=str(raw.get("created_at") or ""),
            last_checked_at=(
                raw.get("last_checked_at") if isinstance(raw.get("last_checked_at"), str) else None
            ),
            last_error=raw.get("last_error") if isinstance(raw.get("last_error"), str) else None,
        )


def render_template(template: str, item: FeedItem, source_name: str) -> str:
    """Safely substitute placeholders without `str.format` attribute traversal."""
    tpl = (template or DEFAULT_TEMPLATE).strip() or DEFAULT_TEMPLATE
    replacements = {
        "{title}": item.title.strip(),
        "{link}": item.link.strip(),
        "{summary}": " ".join(item.summary.split())[:160],
        "{source}": source_name.strip(),
        "{tag}": item.tag.strip(),
        "{repo}": item.repo.strip(),
    }
    text = tpl
    for token, value in replacements.items():
        text = text.replace(token, value)
    text = " ".join(text.split())
    if len(text) <= MAX_DRAFT_CHARS:
        return text
    # Preserve link at the end when truncating if present.
    link = item.link.strip()
    if link and link in text and len(link) < MAX_DRAFT_CHARS - 10:
        without = text.replace(link, "").strip()
        budget = MAX_DRAFT_CHARS - len(link) - 2
        return f"{without[:budget].rstrip()}… {link}".strip()
    return text[: MAX_DRAFT_CHARS - 1].rstrip() + "…"


def parse_rss_or_atom(xml_text: str) -> list[FeedItem]:
    """Parse RSS 2.0 or Atom XML safely using defusedxml."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"Could not parse feed XML: {exc}") from None

    items: list[FeedItem] = []
    # RSS 2.0: <rss><channel><item>...
    channel = root.find("channel")
    if channel is not None:
        for node in channel.findall("item"):
            title = (node.findtext("title") or "").strip()
            link = (node.findtext("link") or "").strip()
            guid = (node.findtext("guid") or "").strip()
            desc = (node.findtext("description") or "").strip()
            item_id = guid or link or title
            if not item_id:
                continue
            items.append(FeedItem(item_id=item_id, title=title or link, link=link, summary=desc))
        return items

    # Atom: <feed xmlns="http://www.w3.org/2005/Atom"><entry>...
    entries = root.findall(f"{_ATOM_NS}entry") or root.findall("entry")
    for entry in entries:
        title = (entry.findtext(f"{_ATOM_NS}title") or entry.findtext("title") or "").strip()
        entry_id = (entry.findtext(f"{_ATOM_NS}id") or entry.findtext("id") or "").strip()
        summary = (
            entry.findtext(f"{_ATOM_NS}summary")
            or entry.findtext("summary")
            or entry.findtext(f"{_ATOM_NS}content")
            or entry.findtext("content")
            or ""
        ).strip()
        link = ""
        for ln in entry.findall(f"{_ATOM_NS}link") or entry.findall("link"):
            href = (ln.attrib.get("href") or "").strip()
            rel = (ln.attrib.get("rel") or "alternate").strip()
            if href and (rel == "alternate" or not link):
                link = href
        item_id = entry_id or link or title
        if not item_id:
            continue
        items.append(FeedItem(item_id=item_id, title=title or link, link=link, summary=summary))
    return items


def parse_github_releases(payload: Any, repo: str) -> list[FeedItem]:
    """Parse GitHub `/repos/{owner}/{repo}/releases` JSON list into FeedItems."""
    if not isinstance(payload, list):
        return []
    out: list[FeedItem] = []
    for rel in payload:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        rel_id = str(rel.get("id") or rel.get("tag_name") or "").strip()
        tag = str(rel.get("tag_name") or "").strip()
        title = str(rel.get("name") or tag or f"{repo} release").strip()
        link = str(rel.get("html_url") or "").strip()
        body = str(rel.get("body") or "").strip()
        if not rel_id:
            continue
        out.append(
            FeedItem(
                item_id=f"gh:{repo}:{rel_id}",
                title=title,
                link=link,
                summary=body[:300],
                tag=tag,
                repo=repo,
            )
        )
    return out


def fetch_feed_items(source: FeedSource, *, timeout: float = 10.0) -> list[FeedItem]:
    """Fetch and parse items for one `FeedSource` over HTTP with SSRF & size guards."""
    headers = {"User-Agent": "BotRBAC-FeedPoster/1.0"}
    if source.kind == FEED_GITHUB:
        repo = normalize_github_repo(source.target)
        if not repo:
            raise ValueError("Invalid GitHub repository (expected owner/repo).")
        url = f"https://api.github.com/repos/{repo}/releases?per_page=10"
        headers["Accept"] = "application/vnd.github+json"
        resp = httpx.get(url, headers=headers, timeout=timeout, follow_redirects=False)
        if resp.status_code != 200:
            raise RuntimeError(f"GitHub returned HTTP {resp.status_code}.")
        return parse_github_releases(resp.json(), repo)

    ok, reason = is_safe_public_url(source.target)
    if not ok:
        raise ValueError(reason)
    with httpx.stream(
        "GET", source.target, headers=headers, timeout=timeout, follow_redirects=False
    ) as resp:
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("location") or ""
            ok2, reason2 = is_safe_public_url(location)
            if not ok2:
                raise ValueError(f"Feed redirected to disallowed URL: {reason2}")
            resp2 = httpx.get(location, headers=headers, timeout=timeout, follow_redirects=False)
            if resp2.status_code != 200:
                raise RuntimeError(f"Feed returned HTTP {resp2.status_code}.")
            body = resp2.text[:MAX_FEED_BYTES]
            return parse_rss_or_atom(body)
        if resp.status_code != 200:
            raise RuntimeError(f"Feed returned HTTP {resp.status_code}.")
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_bytes():
            total += len(chunk)
            if total > MAX_FEED_BYTES:
                chunks.append(chunk[: MAX_FEED_BYTES - (total - len(chunk))])
                break
            chunks.append(chunk)
        xml_text = b"".join(chunks).decode("utf-8", errors="replace")
    return parse_rss_or_atom(xml_text)


class FeedStore:
    """Per-person feed sources and deduplication state."""

    def __init__(
        self,
        store: KeyValueStore,
        key: str = TWITTER_FEEDS_KEY,
        seen_key: str = TWITTER_FEEDS_SEEN_KEY,
    ) -> None:
        self.store = store
        self.key = key
        self.seen_key = seen_key

    def list(self) -> list[FeedSource]:
        out: list[FeedSource] = []
        for raw in self.store.hgetall(self.key).values():
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            src = FeedSource.from_dict(data)
            if src is not None:
                out.append(src)
        out.sort(key=lambda s: s.created_at, reverse=True)
        return out

    def get(self, feed_id: str) -> FeedSource | None:
        raw = self.store.hget(self.key, feed_id)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return FeedSource.from_dict(data)

    def add(
        self,
        *,
        kind: str,
        target: str,
        name: str = "",
        template: str = DEFAULT_TEMPLATE,
        auto_approve: bool = False,
        check_dns: bool = True,
    ) -> FeedSource:
        if kind not in FEED_KINDS:
            raise ValueError("Feed kind must be 'rss' or 'github_releases'.")
        if len(self.list()) >= MAX_FEEDS:
            raise ValueError(f"At most {MAX_FEEDS} feed sources are allowed.")
        cleaned_target = target.strip()
        if kind == FEED_GITHUB:
            repo = normalize_github_repo(cleaned_target)
            if not repo:
                raise ValueError("Enter a GitHub repository like owner/repo.")
            cleaned_target = repo
            default_name = f"GitHub: {repo}"
        else:
            if check_dns:
                ok, reason = is_safe_public_url(cleaned_target)
                if not ok:
                    raise ValueError(reason)
            elif not cleaned_target.startswith(("https://", "http://")):
                raise ValueError("Feed URL must start with https:// or http://.")
            default_name = urlsplit(cleaned_target).hostname or cleaned_target[:40]
        src = FeedSource(
            id=f"fd_{secrets.token_urlsafe(8)}",
            name=(name.strip() or default_name)[:100],
            kind=kind,
            target=cleaned_target[:500],
            template=(template.strip() or DEFAULT_TEMPLATE)[:280],
            auto_approve=bool(auto_approve),
            enabled=True,
            created_at=utc_now(),
        )
        self.store.hset(self.key, src.id, json.dumps(src.to_dict()))
        return src

    def update(self, source: FeedSource) -> None:
        self.store.hset(self.key, source.id, json.dumps(source.to_dict()))

    def delete(self, feed_id: str) -> FeedSource | None:
        src = self.get(feed_id)
        if src is None:
            return None
        self.store.hdel(self.key, feed_id)
        self.store.hdel(self.seen_key, feed_id)
        return src

    def seen_ids(self, feed_id: str) -> list[str]:
        raw = self.store.hget(self.seen_key, feed_id)
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except ValueError:
            return []
        return [str(x) for x in data] if isinstance(data, list) else []

    def save_seen_ids(self, feed_id: str, ids: list[str]) -> None:
        self.store.hset(self.seen_key, feed_id, json.dumps(ids[-MAX_SEEN_PER_FEED:]))

    def clear(self) -> int:
        keys = list(self.store.hgetall(self.key))
        for k in keys:
            self.store.hdel(self.key, k)
            self.store.hdel(self.seen_key, k)
        return len(keys)


def poll_feeds(
    feeds: FeedStore,
    drafts: DraftQueue,
    *,
    fetcher: Callable[[FeedSource], list[FeedItem]] = fetch_feed_items,
    auto_publish: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Poll all enabled feed sources, dedupe items, and enqueue drafts (or auto-publish)."""
    drafted = 0
    published = 0
    errors: list[str] = []

    for src in feeds.list():
        if not src.enabled:
            continue
        now = utc_now()
        try:
            items = fetcher(src)
        except Exception as exc:  # noqa: BLE001 - one bad feed must not stop others
            err = str(exc)[:200]
            errors.append(f"{src.name}: {err}")
            feeds.update(
                FeedSource(
                    **{**src.to_dict(), "last_checked_at": now, "last_error": err},
                )
            )
            continue

        seen = feeds.seen_ids(src.id)
        seen_set = set(seen)
        new_items: list[FeedItem] = []
        for item in items:
            if item.item_id not in seen_set:
                new_items.append(item)
                seen_set.add(item.item_id)
                seen.append(item.item_id)

        for item in new_items[:MAX_ITEMS_PER_POLL]:
            text = render_template(src.template, item, src.name)
            if src.auto_approve and auto_publish is not None:
                try:
                    result = auto_publish(text)
                    draft = drafts.create(text, created_by=f"feed:{src.name}", source="feed")
                    drafts.mark_published(
                        draft.id,
                        post_id=result.get("id"),
                        post_url=result.get("url"),
                    )
                    published += 1
                    continue
                except Exception as exc:  # noqa: BLE001 - fall back to draft queue
                    errors.append(f"{src.name}: auto-publish failed ({type(exc).__name__}); queued")
            drafts.create(text, created_by=f"feed:{src.name}", source="feed")
            drafted += 1

        feeds.save_seen_ids(src.id, seen)
        feeds.update(
            FeedSource(
                **{**src.to_dict(), "last_checked_at": now, "last_error": None},
            )
        )

    return {"drafted": drafted, "published": published, "errors": errors}
