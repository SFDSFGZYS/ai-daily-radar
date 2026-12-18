#!/usr/bin/env python3
"""AI Daily Radar: collect, curate, translate, archive, and push a daily brief."""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import dataclasses
import datetime as dt
import email.utils
import gzip
import hashlib
import hmac
import html
import json
import logging
import math
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any


LOGGER = logging.getLogger("ai-daily-radar")
UTC = dt.timezone.utc
CST = dt.timezone(dt.timedelta(hours=8))

STATUS_BY_SOURCE_TYPE = {
    "官方": "官方确认",
    "媒体": "媒体报道",
    "论文": "论文预印本",
    "开源": "开源项目",
    "社区": "社区讨论",
}

AI_REGEX = re.compile(
    r"(?i)(?:"
    r"\b(?:ai|agi|llm|llms|gpt|chatgpt|openai|anthropic|claude|gemini|deepmind|"
    r"deepseek|qwen|llama|mistral|grok|xai|copilot|cursor|rag|genai|"
    r"machine learning|deep learning|neural network|transformer|diffusion model|"
    r"multimodal|multi-modal|reasoning model|ai agent|ai agents|generative ai|"
    r"inference|fine-tuning|fine-tune|computer vision|embodied ai|humanoid robot|"
    r"robotics|model context protocol|mcp)\b"
    r"|人工智能|具身智能|大模型|机器学习|深度学习|智能体|生成式|多模态|推理模型|开源模型|世界模型"
    r")"
)

POSITIVE_SIGNAL_REGEX = re.compile(
    r"(?i)(?:"
    r"\b(?:launch|launches|launched|release|releases|released|introduc(?:e|es|ed|ing)|"
    r"unveil(?:s|ed|ing)?|open[- ]sourc(?:e|es|ed|ing)|available|generally available|"
    r"funding|raises?|raised|valuation|acquires?|acquired|acquisition|merger|partnership|"
    r"breakthrough|record|benchmark|state[- ]of[- ]the[- ]art|sota|new model|"
    r"reasoning|agentic|copilot|developer|api|security|vulnerability)\b"
    r"|发布|推出|开源|上线|开放|融资|估值|收购|并购|合作|突破|刷新|登顶|榜单|首个|重磅"
    r")"
)

LOW_SIGNAL_REGEX = re.compile(
    r"(?i)(?:"
    r"\b(?:webinar|podcast episode|newsletter|giveaway|coupon|promo code|discount|deal|"
    r"how to watch|live blog|sponsored|hiring|job opening)\b"
    r"|直播预告|抽奖|优惠|促销|招聘|软文|早报|晚报|周报"
    r")"
)

TRANSLATION_CACHE: dict[tuple[str, str], str] = {}
GOOGLE_TRANSLATE_AVAILABLE = True


@dataclasses.dataclass
class Candidate:
    title: str
    url: str
    summary: str
    published_at: dt.datetime
    source: str
    source_type: str
    category_hint: str
    lang: str
    weight: int
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)
    score: float = 0.0
    cid: str = ""


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].split(":")[-1].lower()


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def clean_html(value: str | None) -> str:
    if not value:
        return ""
    text = html.unescape(str(value))
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    return normalize_space(text)


def clean_summary(value: str | None) -> str:
    text = clean_html(value)
    if not text:
        return ""
    text = re.sub(
        r"(?i)^(?:click (?:here )?to (?:read|view) (?:more|the full (?:article|story))|"
        r"read more|continue reading|view original(?: post)?|the post .+ appeared first on .+?)\.?[\s>»…]*$",
        "",
        text,
    )
    text = re.sub(r"点击查看原文\s*>?", "", text)
    text = re.sub(r"(?:阅读全文|继续阅读|查看原文)\s*[>»…]*$", "", text)
    return normalize_space(text)


def truncate(value: str, limit: int) -> str:
    value = normalize_space(value)
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def has_cjk(value: str) -> bool:
    return bool(re.search(r"[\u3400-\u9fff]", value or ""))


def is_english_text(value: str) -> bool:
    return bool(re.search(r"[A-Za-z]", value or "")) and not has_cjk(value or "")


def parse_datetime(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    raw = normalize_space(value)
    if not raw:
        return None
    parsed: dt.datetime | None = None
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        parsed = None
    if parsed is None:
        iso = raw.replace("Z", "+00:00")
        try:
            parsed = dt.datetime.fromisoformat(iso)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    parsed = dt.datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def canonical_url(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return url.strip().lower()
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=False)
    kept = [
        (key, value)
        for key, value in query
        if not key.lower().startswith("utm_")
        and key.lower()
        not in {
            "fbclid",
            "gclid",
            "mc_cid",
            "mc_eid",
            "ref",
            "source",
            "output",
            "cmpid",
        }
    ]
    path = parts.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            path,
            urllib.parse.urlencode(kept),
            "",
        )
    )


def normalized_title(value: str) -> str:
    value = html.unescape(value or "").lower()
    value = re.sub(r"\s[-|–—]\s[^-|–—]{1,35}$", "", value)
    return normalize_space(re.sub(r"[^\w\u3400-\u9fff]+", " ", value))


def secure_url(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        return parts.scheme in {"http", "https"} and bool(parts.netloc)
    except ValueError:
        return False


def ssl_context() -> ssl.SSLContext:
    cafile = os.getenv("RADAR_CA_BUNDLE", "").strip() or None
    return ssl.create_default_context(cafile=cafile)


def decode_body(data: bytes, headers: Any) -> bytes:
    encoding = ""
    if headers is not None:
        encoding = (headers.get("Content-Encoding") or "").lower()
    if encoding == "gzip":
        try:
            return gzip.decompress(data)
        except OSError:
            return data
    return data


def http_get(
    url: str,
    *,
    timeout: float = 20,
    headers: dict[str, str] | None = None,
    max_bytes: int = 6_000_000,
) -> tuple[bytes, Any]:
    request_headers = {
        "User-Agent": "AIDailyRadar/1.0 (automated daily AI brief)",
        "Accept": "application/rss+xml, application/atom+xml, application/xml, "
        "application/json, text/xml, text/html;q=0.8, */*;q=0.5",
        "Accept-Encoding": "identity",
    }
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, headers=request_headers, method="GET")
    with urllib.request.urlopen(request, timeout=timeout, context=ssl_context()) as response:
        data = response.read(max_bytes)
        return decode_body(data, response.headers), response.headers


def http_post_json(
    url: str,
    payload: dict[str, Any],
    *,
    timeout: float = 45,
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request_headers = {
        "User-Agent": "AIDailyRadar/1.0 (automated daily AI brief)",
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
    }
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(
        url, data=body, headers=request_headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=ssl_context()) as response:
            return response.status, decode_body(response.read(), response.headers), response.headers
    except urllib.error.HTTPError as exc:
        try:
            response_body = decode_body(exc.read(), exc.headers)
        except Exception:
            response_body = b""
        return exc.code, response_body, exc.headers


def child_elements(element: ET.Element, *names: str) -> list[ET.Element]:
    wanted = {name.lower() for name in names}
    return [child for child in list(element) if local_name(child.tag) in wanted]


def child_text(element: ET.Element, *names: str) -> str:
    for child in list(element):
        if local_name(child.tag) in {name.lower() for name in names}:
            value = "".join(child.itertext())
            if normalize_space(value):
                return value
    return ""


def extract_link(element: ET.Element) -> str:
    links = child_elements(element, "link")
    href_candidates: list[str] = []
    for link in links:
        href = (link.attrib.get("href") or "").strip()
        rel = (link.attrib.get("rel") or "alternate").lower()
        if href and rel in {"alternate", ""}:
            href_candidates.append(href)
        text = normalize_space("".join(link.itertext()))
        if text and secure_url(text):
            href_candidates.append(text)
    if href_candidates:
        return href_candidates[0]
    guid = normalize_space(child_text(element, "guid", "id"))
    return guid if secure_url(guid) else ""


def parse_feed_entries(data: bytes, source: dict[str, Any]) -> list[Candidate]:
    root = ET.fromstring(data)
    entries: list[ET.Element] = []
    if local_name(root.tag) == "feed":
        entries = [node for node in list(root) if local_name(node.tag) == "entry"]
    else:
        entries = [node for node in root.iter() if local_name(node.tag) == "item"]

    results: list[Candidate] = []
    source_url = source["url"]
    for entry in entries:
        title = clean_html(child_text(entry, "title"))
        link = extract_link(entry)
        if link:
            link = urllib.parse.urljoin(source_url, html.unescape(link))
        if not title or not secure_url(link):
            continue
        raw_summary = child_text(
            entry, "description", "summary", "encoded", "content", "subtitle"
        )
        summary = clean_summary(raw_summary)
        published = parse_datetime(
            child_text(entry, "pubDate", "published", "updated", "date", "issued")
        )
        if published is None:
            continue
        categories = [
            clean_html("".join(node.itertext()))
            for node in child_elements(entry, "category", "subject")
        ]
        if source.get("ai_filter") and not AI_REGEX.search(f"{title} {summary} {' '.join(categories)}"):
            continue
        lang = source.get("lang") or ("zh" if has_cjk(title) else "en")
        results.append(
            Candidate(
                title=truncate(title, 260),
                url=link.strip(),
                summary=truncate(summary, 900),
                published_at=published,
                source=source["name"],
                source_type=source.get("source_type", "媒体"),
                category_hint=source.get("category_hint", "AI 产品与应用"),
                lang=lang,
                weight=int(source.get("weight", 70)),
                metadata={"feed_categories": categories},
            )
        )
    results.sort(key=lambda item: item.published_at, reverse=True)
    return results[: int(source.get("max_items", 25))]


def within_window(candidate: Candidate, now: dt.datetime, max_age_hours: float) -> bool:
    age = (now - candidate.published_at).total_seconds() / 3600.0
    return -0.5 <= age <= max_age_hours


def collect_feed(source: dict[str, Any], now: dt.datetime, max_age_hours: float) -> list[Candidate]:
    data, _ = http_get(source["url"], timeout=float(os.getenv("FEED_TIMEOUT", "18")))
    items = parse_feed_entries(data, source)
    filtered = [item for item in items if within_window(item, now, max_age_hours)]
    return filtered


def extract_meta_content(markup: str, key: str) -> str:
    wanted = key.lower()
    for tag in re.findall(r"(?is)<meta\b[^>]*>", markup):
        attrs = {}
        for match in re.finditer(
            r"""(?is)([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""",
            tag,
        ):
            attrs[match.group(1).lower()] = html.unescape(match.group(2) or match.group(3) or "")
        marker = (attrs.get("property") or attrs.get("name") or "").lower()
        if marker == wanted:
            return normalize_space(attrs.get("content", ""))
    return ""


def anthropic_detail(url: str) -> tuple[str, str]:
    fallback_title = url.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").title()
    try:
        data, headers = http_get(
            url,
            timeout=float(os.getenv("DETAIL_TIMEOUT", "12")),
            headers={"Accept": "text/html,application/xhtml+xml"},
            max_bytes=3_000_000,
        )
        charset = None
        if headers is not None:
            content_type = headers.get("Content-Type") or ""
            match = re.search(r"charset=([^\s;]+)", content_type, re.I)
            if match:
                charset = match.group(1).strip("\"'")
        markup = data.decode(charset or "utf-8", "replace")
        title = (
            extract_meta_content(markup, "og:title")
            or extract_meta_content(markup, "twitter:title")
        )
        if not title:
            found = re.search(r"(?is)<title[^>]*>(.*?)</title>", markup)
            title = clean_html(found.group(1)) if found else ""
        title = re.sub(r"\s*[|–—]\s*Anthropic\s*$", "", title, flags=re.I).strip()
        description = (
            extract_meta_content(markup, "description")
            or extract_meta_content(markup, "og:description")
            or extract_meta_content(markup, "twitter:description")
        )
        return clean_html(title) or fallback_title, clean_html(description)
    except Exception as exc:  # The sitemap entry is still useful without page metadata.
        LOGGER.debug("Anthropic detail fetch failed for %s: %s", url, exc)
        return fallback_title, ""


def collect_anthropic(
    cfg: dict[str, Any], now: dt.datetime, max_age_hours: float
) -> list[Candidate]:
    if not cfg.get("enabled", False):
        return []
    data, _ = http_get(str(cfg["url"]), timeout=float(os.getenv("FEED_TIMEOUT", "18")))
    root = ET.fromstring(data)
    posts: list[tuple[dt.datetime, str, str]] = []
    allowed_path = re.compile(
        r"^https://www\.anthropic\.com/(news|research|institute)/([^/?#]+)/?$"
    )
    for node in root.iter():
        if local_name(node.tag) != "url":
            continue
        loc = ""
        lastmod = ""
        for child in list(node):
            if local_name(child.tag) == "loc":
                loc = normalize_space("".join(child.itertext()))
            elif local_name(child.tag) == "lastmod":
                lastmod = normalize_space("".join(child.itertext()))
        match = allowed_path.match(loc)
        if not match or loc.rstrip("/").rsplit("/", 1)[-1] in {"news", "research", "institute"}:
            continue
        published = parse_datetime(lastmod)
        if published is None:
            continue
        age = (now - published).total_seconds() / 3600.0
        if not (-0.5 <= age <= max_age_hours):
            continue
        posts.append((published, loc, match.group(1)))
    posts.sort(reverse=True)
    posts = posts[: int(cfg.get("max_items", 6))]
    if not posts:
        return []

    detail_map: dict[str, tuple[str, str]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(posts))) as pool:
        future_map = {pool.submit(anthropic_detail, url): url for _, url, _ in posts}
        for future in concurrent.futures.as_completed(future_map):
            url = future_map[future]
            try:
                detail_map[url] = future.result()
            except Exception:
                detail_map[url] = (url.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").title(), "")

    candidates: list[Candidate] = []
    for published, url, section in posts:
        title, description = detail_map.get(url, ("", ""))
        candidates.append(
            Candidate(
                title=truncate(title, 260),
                url=url,
                summary=truncate(description, 900),
                published_at=published,
                source=str(cfg.get("name", "Anthropic")),
                source_type="官方",
                category_hint="论文研究" if section == "research" else "大模型与前沿动态",
                lang="en",
                weight=int(cfg.get("weight", 100)),
                metadata={"content_kind": section},
            )
        )
    return candidates


def collect_arxiv(
    cfg: dict[str, Any], now: dt.datetime, max_age_hours: float
) -> list[Candidate]:
    if not cfg.get("enabled", False):
        return []
    data, _ = http_get(str(cfg["url"]), timeout=float(os.getenv("FEED_TIMEOUT", "18")))
    source = {
        "name": cfg.get("name", "arXiv cs.AI"),
        "url": str(cfg["url"]),
        "source_type": "论文",
        "category_hint": "论文研究",
        "lang": "en",
        "weight": int(cfg.get("weight", 84)),
        "max_items": 25,
        "ai_filter": False,
    }
    items = parse_feed_entries(data, source)
    for item in items:
        if item.url.startswith("http://arxiv.org/"):
            item.url = "https://arxiv.org/" + item.url[len("http://arxiv.org/") :]
    return [item for item in items if within_window(item, now, max_age_hours)]


def collect_github(
    cfg: dict[str, Any], now: dt.datetime, max_age_hours: float
) -> list[Candidate]:
    if not cfg.get("enabled", False):
        return []
    since = (now - dt.timedelta(hours=max_age_hours)).date().isoformat()
    token = os.getenv("GITHUB_TOKEN", "").strip()
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    found: dict[str, Candidate] = {}
    for topic in cfg.get("topics", []):
        query = f"topic:{topic} created:>={since} stars:>={int(cfg.get('min_stars', 3))}"
        params = urllib.parse.urlencode(
            {
                "q": query,
                "sort": "stars",
                "order": "desc",
                "per_page": min(30, int(cfg.get("per_topic", 8))),
            }
        )
        url = f"https://api.github.com/search/repositories?{params}"
        try:
            data, _ = http_get(url, timeout=20, headers=headers)
            payload = json.loads(data.decode("utf-8", "replace"))
        except Exception as exc:
            LOGGER.warning("GitHub search failed for topic %s: %s", topic, exc)
            continue
        for repo in payload.get("items", [])[: int(cfg.get("per_topic", 8))]:
            full_name = str(repo.get("full_name") or "").strip()
            html_url = str(repo.get("html_url") or "").strip()
            created = parse_datetime(str(repo.get("created_at") or ""))
            if not full_name or not secure_url(html_url) or created is None:
                continue
            age = (now - created).total_seconds() / 3600.0
            if not (-0.5 <= age <= max_age_hours):
                continue
            stars = int(repo.get("stargazers_count") or 0)
            language = repo.get("language") or "未标注"
            topics = repo.get("topics") or []
            description = normalize_space(str(repo.get("description") or ""))
            summary_parts = []
            if description:
                summary_parts.append(description)
            summary_parts.append(
                f"主要语言：{language}；Stars：{stars}；Topics：{', '.join(topics[:8]) or '无'}。"
            )
            found[full_name] = Candidate(
                title=full_name,
                url=html_url,
                summary=truncate(" ".join(summary_parts), 900),
                published_at=created,
                source=str(cfg.get("name", "GitHub 新项目")),
                source_type="开源",
                category_hint="开源模型与工具",
                lang="en",
                weight=int(cfg.get("weight", 79)),
                metadata={
                    "stars": stars,
                    "language": language,
                    "topics": topics,
                    "query_topic": topic,
                    "description": description,
                    "keep_title": True,
                },
            )
    return list(found.values())


def collect_hacker_news(
    cfg: dict[str, Any], now: dt.datetime, max_age_hours: float
) -> list[Candidate]:
    if not cfg.get("enabled", False):
        return []
    params = urllib.parse.urlencode(
        {
            "tags": "story",
            "query": "AI",
            "numericFilters": (
                f"created_at_i>{int((now - dt.timedelta(hours=max_age_hours)).timestamp())},"
                f"points>={int(cfg.get('min_points', 25))}"
            ),
            "hitsPerPage": int(cfg.get("limit", 35)),
        }
    )
    url = f"https://hn.algolia.com/api/v1/search_by_date?{params}"
    data, _ = http_get(url, timeout=20)
    payload = json.loads(data.decode("utf-8", "replace"))
    results: list[Candidate] = []
    for hit in payload.get("hits", []):
        title = clean_html(str(hit.get("title") or ""))
        story_text = clean_html(str(hit.get("story_text") or ""))
        if not title or not AI_REGEX.search(f"{title} {story_text}"):
            continue
        points = int(hit.get("points") or 0)
        comments = int(hit.get("num_comments") or 0)
        if points < int(cfg.get("min_points", 25)) and comments < int(
            cfg.get("min_comments", 12)
        ):
            continue
        created_at = parse_datetime(str(hit.get("created_at") or ""))
        if created_at is None:
            continue
        object_id = str(hit.get("objectID") or hit.get("story_id") or "")
        discussion_url = f"https://news.ycombinator.com/item?id={object_id}"
        link = str(hit.get("url") or "").strip()
        if not secure_url(link):
            link = discussion_url
        summary = (
            f"Hacker News 热门讨论：{points} 分，{comments} 条评论。"
            + (f" 帖子补充：{story_text}" if story_text else "")
        )
        results.append(
            Candidate(
                title=truncate(title, 260),
                url=link,
                summary=truncate(summary, 900),
                published_at=created_at,
                source=str(cfg.get("name", "Hacker News")),
                source_type="社区",
                category_hint="AI 产品与应用",
                lang="en",
                weight=int(cfg.get("weight", 66)),
                metadata={
                    "hn_points": points,
                    "hn_comments": comments,
                    "discussion_url": discussion_url,
                },
            )
        )
    return results


def safe_collect(label: str, fn: Any, *args: Any) -> tuple[list[Candidate], bool]:
    try:
        items = fn(*args)
        LOGGER.info("Source %-26s -> %d fresh item(s)", label, len(items))
        return items, True
    except Exception as exc:
        LOGGER.warning("Source %-26s -> failed: %s", label, truncate(str(exc), 180))
        return [], False


def collect_all(
    config: dict[str, Any], now: dt.datetime, max_age_hours: float
) -> tuple[list[Candidate], int, int]:
    jobs: list[tuple[str, Any, tuple[Any, ...]]] = []
    for feed in config.get("feeds", []):
        jobs.append((str(feed.get("name", "feed")), collect_feed, (feed, now, max_age_hours)))
    if config.get("anthropic_sitemap", {}).get("enabled"):
        cfg = config["anthropic_sitemap"]
        jobs.append((str(cfg.get("name", "Anthropic")), collect_anthropic, (cfg, now, max_age_hours)))
    if config.get("arxiv", {}).get("enabled"):
        cfg = config["arxiv"]
        jobs.append((str(cfg.get("name", "arXiv")), collect_arxiv, (cfg, now, max_age_hours)))
    if config.get("github_search", {}).get("enabled"):
        cfg = config["github_search"]
        jobs.append((str(cfg.get("name", "GitHub")), collect_github, (cfg, now, max_age_hours)))
    if config.get("hacker_news", {}).get("enabled"):
        cfg = config["hacker_news"]
        jobs.append((str(cfg.get("name", "Hacker News")), collect_hacker_news, (cfg, now, max_age_hours)))

    all_items: list[Candidate] = []
    succeeded = 0
    failed = 0
    workers = max(1, min(10, int(os.getenv("RADAR_WORKERS", "8"))))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(safe_collect, label, fn, *args): label
            for label, fn, args in jobs
        }
        for future in concurrent.futures.as_completed(futures):
            try:
                items, ok = future.result()
                if ok:
                    succeeded += 1
                    all_items.extend(items)
                else:
                    failed += 1
            except Exception as exc:
                failed += 1
                LOGGER.warning("Collector wrapper failed: %s", exc)
    return all_items, succeeded, failed


def title_tokens(value: str) -> set[str]:
    return {token for token in normalized_title(value).split() if len(token) > 1}


def similar_titles(left: str, right: str) -> bool:
    a = normalized_title(left)
    b = normalized_title(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) >= 16 and len(b) >= 16 and (a in b or b in a):
        return True
    ta = title_tokens(left)
    tb = title_tokens(right)
    if len(ta) >= 4 and len(tb) >= 4:
        overlap = len(ta & tb) / len(ta | tb)
        if overlap >= 0.72:
            return True
    if min(len(a), len(b)) >= 18:
        return SequenceMatcher(None, a, b).ratio() >= 0.9
    return False


def deduplicate(candidates: list[Candidate]) -> list[Candidate]:
    ranked = sorted(
        candidates,
        key=lambda item: (item.weight, len(item.summary), item.published_at),
        reverse=True,
    )
    kept: list[Candidate] = []
    seen_urls: dict[str, int] = {}
    for candidate in ranked:
        url_key = canonical_url(candidate.url)
        if url_key in seen_urls:
            continue
        duplicate_index = None
        for index, existing in enumerate(kept):
            if similar_titles(candidate.title, existing.title):
                duplicate_index = index
                break
        if duplicate_index is not None:
            # Prefer a first-party or higher-weight source, then the richer summary.
            existing = kept[duplicate_index]
            if candidate.weight > existing.weight:
                kept[duplicate_index] = candidate
            continue
        seen_urls[url_key] = len(kept)
        kept.append(candidate)
    return kept


def rank_candidates(candidates: list[Candidate], now: dt.datetime) -> list[Candidate]:
    for candidate in candidates:
        age_hours = max(0.0, (now - candidate.published_at).total_seconds() / 3600.0)
        recency = max(0.0, 1.0 - age_hours / 72.0) * 18.0
        score = float(candidate.weight) + recency
        if candidate.source_type == "官方":
            score += 12.0
            score *= 1.08
        elif candidate.source_type == "论文":
            score += 3.0
        elif candidate.source_type == "开源":
            score += 4.0
        elif candidate.source_type == "媒体":
            score += 1.0
        text = f"{candidate.title} {candidate.summary}"
        if POSITIVE_SIGNAL_REGEX.search(text):
            score += 8.0
        if LOW_SIGNAL_REGEX.search(text):
            score -= 16.0
        if candidate.metadata.get("hn_points"):
            score += min(12.0, math.log1p(float(candidate.metadata["hn_points"])) * 2.7)
        if candidate.metadata.get("stars"):
            score += min(10.0, math.log1p(float(candidate.metadata["stars"])) * 2.2)
        if candidate.metadata.get("is_rumor") or re.search(r"(?i)\b(?:rumor|reportedly|may be)\b", text):
            score -= 8.0
        candidate.score = round(score, 3)
    return sorted(candidates, key=lambda item: (item.score, item.published_at), reverse=True)


def build_shortlist(
    candidates: list[Candidate], categories: list[str], per_category: int = 9
) -> list[Candidate]:
    grouped: dict[str, list[Candidate]] = defaultdict(list)
    for candidate in candidates:
        category = (
            candidate.category_hint
            if candidate.category_hint in categories
            else categories[-1]
        )
        candidate.category_hint = category
        grouped[category].append(candidate)
    shortlist: list[Candidate] = []
    for category in categories:
        shortlist.extend(
            sorted(
                grouped.get(category, []),
                key=lambda item: (item.score, item.published_at),
                reverse=True,
            )[:per_category]
        )
    shortlist.sort(
        key=lambda item: (
            categories.index(item.category_hint),
            -item.score,
            -item.published_at.timestamp(),
        )
    )
    for index, candidate in enumerate(shortlist, start=1):
        candidate.cid = f"C{index:02d}"
    return shortlist


def select_fallback(
    candidates: list[Candidate],
    categories: list[str],
    max_items: int = 10,
    max_per_source: int = 2,
    max_per_category: int = 3,
) -> list[Candidate]:
    ordered = sorted(
        candidates, key=lambda item: (item.score, item.published_at), reverse=True
    )
    selected: list[Candidate] = []
    selected_ids: set[int] = set()
    category_counts: Counter[str] = Counter()
    source_counts: Counter[str] = Counter()

    def add(candidate: Candidate) -> None:
        selected.append(candidate)
        selected_ids.add(id(candidate))
        category_counts[candidate.category_hint] += 1
        source_counts[candidate.source] += 1

    # First give every represented category a fair chance.
    for _ in range(2):
        for category in categories:
            if len(selected) >= max_items or category_counts[category] >= max_per_category:
                continue
            for candidate in ordered:
                if (
                    id(candidate) not in selected_ids
                    and candidate.category_hint == category
                    and source_counts[candidate.source] < max_per_source
                ):
                    add(candidate)
                    break

    # Fill remaining slots by overall score while preserving source diversity.
    for candidate in ordered:
        if len(selected) >= max_items:
            break
        if (
            id(candidate) in selected_ids
            or category_counts[candidate.category_hint] >= max_per_category
            or source_counts[candidate.source] >= max_per_source
        ):
            continue
        add(candidate)

    # On sparse days, allow a third item from the same source before leaving slots empty.
    for candidate in ordered:
        if len(selected) >= max_items:
            break
        if id(candidate) not in selected_ids and category_counts[candidate.category_hint] < max_per_category:
            add(candidate)

    selected.sort(
        key=lambda item: (
            categories.index(item.category_hint),
            -item.score,
            -item.published_at.timestamp(),
        )
    )
    return selected


def translate_text(text: str, target: str = "zh-CN") -> str | None:
    global GOOGLE_TRANSLATE_AVAILABLE
    source_text = normalize_space(text)
    if not source_text:
        return ""
    if has_cjk(source_text):
        return source_text
    source_text = truncate(source_text, 450)
    cache_key = (source_text, target)
    if cache_key in TRANSLATION_CACHE:
        return TRANSLATION_CACHE[cache_key]

    if GOOGLE_TRANSLATE_AVAILABLE:
        try:
            params = urllib.parse.urlencode(
                {
                    "client": "gtx",
                    "sl": "auto",
                    "tl": target,
                    "dt": "t",
                    "q": source_text,
                }
            )
            data, _ = http_get(
                f"https://translate.googleapis.com/translate_a/single?{params}",
                timeout=6,
                headers={"Accept": "application/json"},
            )
            payload = json.loads(data.decode("utf-8", "replace"))
            translated = normalize_space(
                "".join(
                    str(segment[0])
                    for segment in payload[0]
                    if isinstance(segment, list) and segment and segment[0]
                )
            )
            if translated:
                TRANSLATION_CACHE[cache_key] = translated
                return translated
        except Exception as exc:
            GOOGLE_TRANSLATE_AVAILABLE = False
            LOGGER.info("Public Google translate endpoint unavailable; using backup (%s)", truncate(str(exc), 80))

    try:
        params = urllib.parse.urlencode({"q": source_text, "langpair": f"en|{target}"})
        data, _ = http_get(
            f"https://api.mymemory.translated.net/get?{params}",
            timeout=10,
            headers={"Accept": "application/json"},
        )
        payload = json.loads(data.decode("utf-8", "replace"))
        if payload.get("quotaFinished") or int(payload.get("responseStatus", 500)) >= 400:
            return None
        translated = normalize_space(
            html.unescape(str((payload.get("responseData") or {}).get("translatedText") or ""))
        )
        if translated and not translated.lower().startswith("mymemory warning"):
            TRANSLATION_CACHE[cache_key] = translated
            return translated
    except Exception as exc:
        LOGGER.warning("Backup translation failed: %s", truncate(str(exc), 120))
    return None


def format_beijing(value: dt.datetime, pattern: str = "%m-%d %H:%M") -> str:
    return value.astimezone(CST).strftime(pattern)


def candidate_prompt_payload(candidate: Candidate) -> dict[str, Any]:
    return {
        "candidate_id": candidate.cid,
        "title": truncate(candidate.title, 220),
        "source": candidate.source,
        "source_type": candidate.source_type,
        "category_hint": candidate.category_hint,
        "published_beijing": format_beijing(candidate.published_at),
        "summary": truncate(candidate.summary, 300),
    }


def extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("model response did not contain a JSON object")


def build_llm_prompts(
    shortlist: list[Candidate], now: dt.datetime, categories: list[str], max_items: int
) -> tuple[str, str]:
    system_prompt = (
        "你是一名严谨的中文 AI 技术编辑。你只能依据用户提供的候选材料进行筛选、翻译和总结，"
        "不得编造事实、数字、发布时间、因果关系或链接。只输出合法 JSON，不要输出 Markdown 代码块或额外说明。"
    )
    payload = [candidate_prompt_payload(item) for item in shortlist]
    user_prompt = f"""
今天是 {now.astimezone(CST).strftime('%Y年%m月%d日')}（北京时间）。请从下列候选中制作一份中文《AI 技术日报》。

选稿要求：
1. 最多选 {max_items} 条，优先选 10-{max_items} 条最值得关注的动态；候选不足或质量不够时可以更少，不要凑数。
2. 尽量覆盖下列全部方向，每个方向最多 3 条：
   {json.dumps(categories, ensure_ascii=False)}
3. 优先级：官方发布、重要模型/产品更新、关键技术论文或开源项目、包含实质信息的媒体报道、热门社区讨论；忽略营销软文、教程、招聘、优惠、纯观点和重复报道。
4. 同一事件只保留一条，优先采用一手来源。媒体传闻只能按“媒体报道”表述，不得写成确定事实。
5. 所有英文标题和摘要都必须翻译成自然、准确的简体中文。公司名、产品名、模型名和必要术语可以保留英文。
   title_zh 简洁明确，不要标题党；summary_zh 用 2-3 句中文说明“是什么 + 关键信息 + 为什么值得关注”。
6. category 必须严格使用上面给出的类别原文。importance 为 1-5 的整数。
7. 只输出以下 JSON 结构，不要输出任何其他文字：
{{
  "overview": "1-2 句中文今日概览，概括主要方向；如果内容零散就如实说明",
  "items": [
    {{
      "candidate_id": "C01",
      "category": "大模型与前沿动态",
      "title_zh": "中文标题",
      "summary_zh": "中文摘要，包含是什么和为什么值得关注",
      "importance": 5
    }}
  ]
}}

候选列表：
{json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}
""".strip()
    return system_prompt, user_prompt


def gemini_model_score(model_name: str) -> float:
    name = model_name.lower()
    excluded = (
        "embed",
        "image",
        "imagen",
        "veo",
        "tts",
        "audio",
        "live",
        "computer-use",
        "robotics",
        "aqa",
        "learnlm",
    )
    if any(token in name for token in excluded):
        return -1000.0
    score = 0.0
    version = re.search(r"gemini-(\d+(?:\.\d+)?)", name)
    if version:
        try:
            score += float(version.group(1)) * 100.0
        except ValueError:
            pass
    if "flash-lite" in name:
        score += 45.0
    elif "flash" in name:
        score += 40.0
    elif "pro" in name:
        score += 12.0
    else:
        score -= 60.0
    if "preview" in name or "experimental" in name or "exp" in name:
        score -= 30.0
    if "latest" in name:
        score -= 4.0
    return score


def pick_gemini_model(api_key: str) -> str:
    explicit = os.getenv("GEMINI_MODEL", "").strip()
    if explicit:
        return explicit
    try:
        params = urllib.parse.urlencode({"pageSize": 1000, "key": api_key})
        data, _ = http_get(
            f"https://generativelanguage.googleapis.com/v1beta/models?{params}",
            timeout=20,
            headers={"Accept": "application/json"},
        )
        payload = json.loads(data.decode("utf-8", "replace"))
        models: list[str] = []
        for item in payload.get("models", []):
            methods = item.get("supportedGenerationMethods") or item.get("supportedActions") or []
            name = str(item.get("name") or "")
            if "generateContent" not in methods or not name.startswith("models/"):
                continue
            short_name = name.split("/", 1)[1]
            if gemini_model_score(short_name) > 0:
                models.append(short_name)
        if models:
            return max(models, key=lambda name: (gemini_model_score(name), name))
    except urllib.error.HTTPError as exc:
        LOGGER.info("Could not list Gemini models (HTTP %s); trying built-in fallbacks", exc.code)
    except Exception as exc:
        LOGGER.info("Could not list Gemini models (%s); trying built-in fallbacks", type(exc).__name__)
    return "gemini-2.5-flash-lite"


def call_gemini(system_prompt: str, user_prompt: str) -> tuple[str, str]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured")
    primary_model = pick_gemini_model(api_key)
    fallback_models = [
        primary_model,
        "gemini-2.5-flash-lite",
        "gemini-2.5-flash",
        "gemini-2.0-flash",
    ]
    models: list[str] = []
    for model in fallback_models:
        if model not in models:
            models.append(model)
    last_error = "unknown Gemini error"
    for model in models:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{urllib.parse.quote(model, safe='')}:generateContent?key={urllib.parse.quote(api_key, safe='')}"
        )
        request_body = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 8192,
                "responseMimeType": "application/json",
            },
        }
        status, body, _ = http_post_json(url, request_body, timeout=90)
        if 200 <= status < 300:
            payload = json.loads(body.decode("utf-8", "replace"))
            candidates = payload.get("candidates") or []
            if candidates:
                parts = ((candidates[0].get("content") or {}).get("parts")) or []
                text = "".join(str(part.get("text") or "") for part in parts)
                if text.strip():
                    return text, f"Gemini / {model}"
            last_error = "Gemini returned no text"
        else:
            excerpt = body.decode("utf-8", "replace")[:300]
            last_error = f"Gemini HTTP {status}: {excerpt}"
            if status not in {404, 400}:
                break
    raise RuntimeError(last_error)


def message_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        for key in ("text", "content", "value"):
            value = content.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                value = part.get("text")
                if isinstance(value, dict):
                    value = value.get("value") or value.get("text")
                if value is None:
                    value = part.get("content")
                if isinstance(value, str):
                    parts.append(value)
        return "".join(parts).strip()
    return ""


def parse_openai_compatible_response(
    response: dict[str, Any], model: str
) -> tuple[str, dict[str, Any]]:
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        diagnostic = {
            "top_level_keys": sorted(response.keys())[:12],
            "error": truncate(str(response.get("error") or ""), 180),
        }
        return "", diagnostic
    choice = choices[0] if isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    raw_content = message.get("content")
    text = message_text(raw_content)
    if not text:
        legacy_text = choice.get("text")
        if isinstance(legacy_text, str):
            text = legacy_text.strip()
    reasoning = message.get("reasoning_content")
    if reasoning is None:
        reasoning = message.get("reasoning")
    if not text and reasoning:
        reasoning_text = message_text(reasoning)
        if reasoning_text:
            # A few reasoning-model gateways put the final JSON in the reasoning
            # field. Accept it only when it is the exact brief JSON we requested.
            try:
                parsed_reasoning = extract_json_object(reasoning_text)
                if "overview" in parsed_reasoning and "items" in parsed_reasoning:
                    text = reasoning_text
            except (ValueError, json.JSONDecodeError):
                pass
    usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
    diagnostic = {
        "finish_reason": choice.get("finish_reason"),
        "message_keys": sorted(message.keys())[:16],
        "content_type": type(raw_content).__name__,
        "content_chars": len(text),
        "reasoning_present": bool(reasoning),
        "prompt_tokens": usage.get("prompt_tokens") or usage.get("input_tokens"),
        "completion_tokens": usage.get("completion_tokens") or usage.get("output_tokens"),
        "top_level_keys": sorted(response.keys())[:12],
    }
    return text, diagnostic


def lowered_token_limit(error_text: str, current: int) -> int | None:
    for match in re.finditer(
        r"(?i)(?:at most|maximum(?: is| of)?|less than or equal to|<=|supports? up to)"
        r"\s*(\d{3,6})",
        error_text,
    ):
        value = int(match.group(1))
        if 256 <= value < current:
            return value
    if "max_tokens" in error_text.lower() and current > 4096:
        return 4096
    return None


def call_openai_compatible(system_prompt: str, user_prompt: str) -> tuple[str, str]:
    api_key = os.getenv("LLM_API_KEY", "").strip()
    base_url = os.getenv("LLM_BASE_URL", "").strip()
    model = os.getenv("LLM_MODEL", "").strip()
    if not (api_key and base_url and model):
        raise RuntimeError("LLM_API_KEY, LLM_BASE_URL and LLM_MODEL are required together")
    endpoint = base_url.rstrip("/")
    if not endpoint.endswith("/chat/completions"):
        endpoint += "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        requested_limit = int(os.getenv("LLM_MAX_TOKENS", "8192"))
    except ValueError:
        requested_limit = 8192
    token_limit = max(1024, min(32768, requested_limit))
    token_field = "max_tokens"
    include_response_format = True
    include_temperature = True
    last_diagnostic: dict[str, Any] = {}
    last_http_error = ""

    for _attempt in range(5):
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            token_field: token_limit,
        }
        if include_temperature:
            payload["temperature"] = 0.2
        if include_response_format:
            payload["response_format"] = {"type": "json_object"}

        status, body, _ = http_post_json(endpoint, payload, timeout=120, headers=headers)
        body_text = body.decode("utf-8", "replace")

        if status in {400, 422}:
            last_http_error = f"HTTP {status}: {body_text[:300]}"
            error_lower = body_text.lower()
            changed = False
            if include_response_format:
                # Many OpenAI-compatible gateways reject response_format.
                include_response_format = False
                changed = True
            elif token_field == "max_tokens" and (
                "max_completion_tokens" in error_lower
                or (
                    "max_tokens" in error_lower
                    and any(
                        phrase in error_lower
                        for phrase in ("unsupported", "not supported", "unknown", "extra")
                    )
                )
            ):
                token_field = "max_completion_tokens"
                changed = True
            elif include_temperature and "temperature" in error_lower:
                include_temperature = False
                changed = True
            elif token_field in error_lower or "max_tokens" in error_lower:
                new_limit = lowered_token_limit(body_text, token_limit)
                if new_limit and new_limit != token_limit:
                    token_limit = new_limit
                    changed = True
            if changed:
                continue
            break

        if not (200 <= status < 300):
            last_http_error = f"HTTP {status}: {body_text[:300]}"
            break

        try:
            response = json.loads(body_text)
        except json.JSONDecodeError:
            last_http_error = f"invalid JSON response: {body_text[:180]}"
            break
        if not isinstance(response, dict):
            last_http_error = "response JSON is not an object"
            break

        content, diagnostic = parse_openai_compatible_response(response, model)
        if content:
            return content, f"OpenAI-compatible / {model}"
        last_diagnostic = diagnostic

        # Some reasoning-model gateways return an empty final message when JSON
        # mode or the completion budget is too tight. Retry with simpler options.
        if include_response_format:
            include_response_format = False
            continue
        if token_field == "max_tokens" and token_limit < 16384:
            token_limit = min(16384, token_limit * 2)
            continue
        if token_field == "max_tokens":
            token_field = "max_completion_tokens"
            include_temperature = False
            continue
        break

    details = last_http_error
    if last_diagnostic:
        details = json.dumps(last_diagnostic, ensure_ascii=False, separators=(",", ":"))
    raise RuntimeError(f"OpenAI-compatible endpoint returned no text ({details})")


def translate_for_fallback(text: str) -> tuple[str, bool]:
    if not text:
        return "", True
    if has_cjk(text):
        return text, True
    translated = translate_text(truncate(text, 260))
    if translated and has_cjk(translated):
        return translated, True
    return text, False


def fallback_brief(
    selected: list[Candidate],
    categories: list[str],
    window_hours: float,
    reason: str,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    translation_failures = 0
    for candidate in selected:
        keep_title = bool(candidate.metadata.get("keep_title"))
        if candidate.lang == "en" and not keep_title:
            title_zh, title_ok = translate_for_fallback(candidate.title)
            original_title = candidate.title if is_english_text(candidate.title) else ""
        else:
            title_zh, title_ok, original_title = candidate.title, True, ""
        if candidate.metadata.get("stars") is not None:
            desc = str(candidate.metadata.get("description") or "")
            meta_bits = [
                f"主要语言：{candidate.metadata.get('language') or '未标注'}",
                f"Stars：{candidate.metadata.get('stars')}",
            ]
            topics = candidate.metadata.get("topics") or []
            if topics:
                meta_bits.append(f"Topics：{', '.join(topics[:8])}")
            meta_line = "；".join(meta_bits) + "。"
            if desc:
                desc_zh, desc_ok = translate_for_fallback(truncate(desc, 210))
                summary_zh = f"{desc_zh} {meta_line}"
                summary_ok = desc_ok
            else:
                summary_zh, summary_ok = f"GitHub 近期新建的 AI 开源项目；{meta_line}", True
        elif candidate.summary:
            if candidate.lang == "en" and not has_cjk(candidate.summary):
                summary_zh, summary_ok = translate_for_fallback(truncate(candidate.summary, 240))
            elif candidate.lang == "zh" or has_cjk(candidate.summary):
                summary_zh, summary_ok = truncate(candidate.summary, 260), True
            else:
                summary_zh, summary_ok = translate_for_fallback(truncate(candidate.summary, 240))
        else:
            summary_zh, summary_ok = f"来自{candidate.source}的{candidate.category_hint}动态，点击原文查看详情。", True
        if not title_ok or not summary_ok:
            translation_failures += 1
        if not has_cjk(summary_zh) and summary_ok:
            summary_zh = "自动摘要暂不可用，请点击原文查看详情。"
        items.append(
            {
                "category": candidate.category_hint,
                "title_zh": clean_html(title_zh),
                "title_original": original_title,
                "summary_zh": clean_html(summary_zh),
                "status": STATUS_BY_SOURCE_TYPE.get(candidate.source_type, "媒体报道"),
                "source_name": candidate.source,
                "url": candidate.url,
                "published_at": candidate.published_at.isoformat(),
                "importance": max(1, min(5, round(candidate.score / 25.0))) if candidate.score else 3,
            }
        )
    covered = list(dict.fromkeys(item["category"] for item in items))
    if items:
        overview = f"共筛出 {len(items)} 条动态，覆盖 {'、'.join(covered)}。"
    else:
        overview = "当前回看窗口内没有捕捉到足够重要的新动态。为避免用旧闻凑数，今天不推送条目。"
    return {
        "overview": overview,
        "items": items,
        "mode": "fallback",
        "mode_label": "基础翻译模式",
        "fallback_reason": truncate(reason, 240),
        "translation_failures": translation_failures,
        "window_hours": round(window_hours, 1),
        "categories": categories,
    }


def llm_brief(
    shortlist: list[Candidate],
    categories: list[str],
    now: dt.datetime,
    max_items: int,
    window_hours: float,
) -> dict[str, Any]:
    system_prompt, user_prompt = build_llm_prompts(shortlist, now, categories, max_items)
    if all(
        os.getenv(name, "").strip() for name in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL")
    ):
        raw, provider = call_openai_compatible(system_prompt, user_prompt)
    elif os.getenv("GEMINI_API_KEY", "").strip():
        raw, provider = call_gemini(system_prompt, user_prompt)
    else:
        raise RuntimeError("no model credentials configured")
    parsed = extract_json_object(raw)
    by_id = {candidate.cid: candidate for candidate in shortlist}
    raw_items = parsed.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("model JSON has no items list")
    chosen: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    per_category: Counter[str] = Counter()
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        cid = str(raw_item.get("candidate_id") or "").strip().upper()
        candidate = by_id.get(cid)
        if candidate is None or cid in seen_ids:
            continue
        category = str(raw_item.get("category") or candidate.category_hint).strip()
        if category not in categories:
            category = candidate.category_hint
        if per_category[category] >= 3:
            continue
        title_zh = clean_html(str(raw_item.get("title_zh") or ""))
        summary_zh = clean_html(str(raw_item.get("summary_zh") or ""))
        if not title_zh or not summary_zh:
            continue
        if candidate.metadata.get("keep_title"):
            title_zh = candidate.title
        if candidate.lang == "en" and not has_cjk(title_zh):
            translated, ok = translate_for_fallback(title_zh)
            if ok:
                title_zh = translated
        if not has_cjk(summary_zh):
            translated, ok = translate_for_fallback(candidate.summary)
            if ok and has_cjk(translated):
                summary_zh = translated
            else:
                summary_zh = "自动摘要暂不可用，请点击原文查看详情。"
        try:
            importance = int(raw_item.get("importance", 3))
        except (TypeError, ValueError):
            importance = 3
        importance = max(1, min(5, importance))
        seen_ids.add(cid)
        per_category[category] += 1
        chosen.append(
            {
                "category": category,
                "title_zh": truncate(title_zh, 120),
                "title_original": (
                    candidate.title
                    if candidate.lang == "en" and is_english_text(candidate.title)
                    else ""
                ),
                "summary_zh": truncate(summary_zh, 360),
                "status": STATUS_BY_SOURCE_TYPE.get(candidate.source_type, "媒体报道"),
                "source_name": candidate.source,
                "url": candidate.url,
                "published_at": candidate.published_at.isoformat(),
                "importance": importance,
            }
        )
        if len(chosen) >= max_items:
            break
    if not chosen and shortlist:
        raise ValueError("model selected no valid candidates")
    chosen.sort(
        key=lambda item: (
            categories.index(item["category"]),
            -int(item["importance"]),
        )
    )
    overview = clean_html(str(parsed.get("overview") or ""))
    if not overview or not has_cjk(overview):
        covered = list(dict.fromkeys(item["category"] for item in chosen))
        overview = (
            f"共筛出 {len(chosen)} 条动态，覆盖 {'、'.join(covered)}。"
            if chosen
            else "当前回看窗口内没有捕捉到足够重要的新动态。"
        )
    return {
        "overview": truncate(overview, 320),
        "items": chosen,
        "mode": "llm",
        "mode_label": f"AI 编辑筛选（{provider}）",
        "fallback_reason": "",
        "translation_failures": 0,
        "window_hours": round(window_hours, 1),
        "categories": categories,
    }


def empty_brief(categories: list[str], window_hours: float) -> dict[str, Any]:
    return {
        "overview": "过去约 {} 小时内没有捕捉到足够重要的新动态。为避免用旧闻凑数，今天不推送条目。".format(
            int(window_hours)
        ),
        "items": [],
        "mode": "empty",
        "mode_label": "无新增动态",
        "fallback_reason": "",
        "translation_failures": 0,
        "window_hours": round(window_hours, 1),
        "categories": categories,
    }


def markdown_link(label: str, url: str) -> str:
    safe_label = re.sub(r"[\[\]\r\n]+", "", label).strip() or "原文"
    safe_url = url.strip().replace("(", "%28").replace(")", "%29").replace(" ", "%20")
    return f"[{safe_label}]({safe_url})"


def render_archive(brief: dict[str, Any], now: dt.datetime) -> str:
    now_bj = now.astimezone(CST)
    lines = [
        f"# AI 技术日报 · {now_bj.strftime('%Y-%m-%d')}",
        "",
        f"> **统计窗口**：过去约 {brief['window_hours']:g} 小时，截至北京时间 {now_bj.strftime('%m-%d %H:%M')}  ",
        f"> **今日概览**：{brief['overview']}",
        "",
    ]
    items: list[dict[str, Any]] = brief.get("items") or []
    if not items:
        lines.extend(
            [
                "今天没有足够重要的新增动态。",
                "",
                f"_生成模式：{brief['mode_label']}_",
                "",
            ]
        )
        return "\n".join(lines)
    for category in brief["categories"]:
        category_items = [item for item in items if item["category"] == category]
        if not category_items:
            continue
        lines.extend([f"## {category}", ""])
        for index, item in enumerate(category_items, start=1):
            published = parse_datetime(item.get("published_at")) or now
            lines.append(f"### {index}. {markdown_link(item['title_zh'], item['url'])}")
            lines.append("")
            lines.append(
                f"`来源`：{item['source_name']} ｜ `状态`：{item['status']} ｜ "
                f"`时间`：{format_beijing(published)}（北京时间）"
            )
            if item.get("title_original") and item["title_original"] != item["title_zh"]:
                lines.append("")
                lines.append(f"原题：{item['title_original']}")
            lines.extend(["", item["summary_zh"], ""])
    lines.extend(
        [
            "---",
            "",
            f"_生成模式：{brief['mode_label']}；统计窗口：过去约 {brief['window_hours']:g} 小时。_",
            "",
        ]
    )
    return "\n".join(lines)


def render_feishu_markdown(brief: dict[str, Any], now: dt.datetime) -> str:
    now_bj = now.astimezone(CST)
    items: list[dict[str, Any]] = brief.get("items") or []
    lines = ["**今日概览**", brief["overview"], "", "———", ""]
    if not items:
        lines.append("今天没有足够重要的新增动态，不用旧闻凑数。")
    for category in brief["categories"]:
        category_items = [item for item in items if item["category"] == category]
        if not category_items:
            continue
        lines.extend([f"**{category}**", ""])
        for item in category_items:
            published = parse_datetime(item.get("published_at")) or now
            lines.append(f"**{markdown_link(item['title_zh'], item['url'])}**")
            lines.append(
                f"{item['status']} · {item['source_name']} · {format_beijing(published)}"
            )
            lines.append(truncate(item["summary_zh"], 320))
            lines.append("")
    lines.append("———")
    lines.append(
        f"窗口：过去约 {brief['window_hours']:g} 小时 ｜ 生成：北京时间 {now_bj.strftime('%m-%d %H:%M')}"
    )
    if brief["mode"] == "fallback":
        if brief.get("translation_failures"):
            lines.append("模式：基础翻译（部分内容自动翻译失败，建议点击原文核对）")
        else:
            lines.append("模式：基础翻译（配置模型密钥后可获得更好的筛选与解读）")
    elif brief["mode"] == "llm":
        lines.append("模式：AI 编辑筛选与中文翻译")
    return "\n".join(lines)


def feishu_signature(timestamp: str, secret: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def build_feishu_card_payload(
    title: str,
    markdown_body: str,
    *,
    secret: str = "",
    timestamp: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "blue",
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": markdown_body},
                }
            ],
        },
    }
    if secret:
        ts = timestamp or str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"] = feishu_signature(ts, secret)
    return payload


def send_feishu_card(webhook: str, title: str, markdown_body: str, secret: str = "") -> None:
    payload = build_feishu_card_payload(title, markdown_body, secret=secret)
    status, body, _ = http_post_json(webhook, payload, timeout=30)
    if not (200 <= status < 300):
        raise RuntimeError(f"Feishu HTTP {status}: {body.decode('utf-8', 'replace')[:300]}")
    try:
        response = json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("Feishu returned a non-JSON response") from exc
    code = response.get("code", response.get("StatusCode", -1))
    if code not in {0, "0"}:
        raise RuntimeError(
            "Feishu rejected the card: "
            f"code={code}, msg={response.get('msg') or response.get('StatusMessage') or response}"
        )


def save_outputs(
    output_dir: Path, brief: dict[str, Any], archive_markdown: str, now: dt.datetime
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    dated_path = output_dir / f"{now.astimezone(CST).strftime('%Y-%m-%d')}.md"
    latest_path = output_dir / "latest.md"
    dated_path.write_text(archive_markdown, encoding="utf-8")
    latest_path.write_text(archive_markdown, encoding="utf-8")
    (output_dir / "latest.json").write_text(
        json.dumps(brief, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return dated_path, latest_path


def build_brief(
    config: dict[str, Any],
    now: dt.datetime,
    *,
    no_llm: bool = False,
    max_items: int = 12,
    primary_lookback_hours: float = 30,
    max_lookback_hours: float = 72,
) -> tuple[dict[str, Any], list[Candidate], int, int]:
    categories: list[str] = list(config["categories"])
    collected, succeeded, failed = collect_all(config, now, max_lookback_hours)
    if succeeded == 0:
        raise RuntimeError("all sources failed; refusing to send an empty report")
    unique = deduplicate(collected)
    ranked = rank_candidates(unique, now)
    primary = [
        candidate
        for candidate in ranked
        if (now - candidate.published_at).total_seconds() / 3600.0
        <= primary_lookback_hours
    ]
    window_hours = primary_lookback_hours
    window_candidates = primary
    if len(primary) < 8 and max_lookback_hours > primary_lookback_hours:
        window_hours = max_lookback_hours
        window_candidates = ranked
        LOGGER.info(
            "Only %d candidate(s) in primary window; expanding to %.0f hours",
            len(primary),
            max_lookback_hours,
        )
    shortlist = build_shortlist(window_candidates, categories)
    LOGGER.info(
        "Collected %d raw, %d unique, %d shortlisted; window=%.0fh; sources ok=%d failed=%d",
        len(collected),
        len(unique),
        len(shortlist),
        window_hours,
        succeeded,
        failed,
    )
    if not shortlist:
        return empty_brief(categories, window_hours), shortlist, succeeded, failed

    brief: dict[str, Any] | None = None
    fallback_reason = ""
    if no_llm:
        fallback_reason = "LLM disabled by --no-llm"
    else:
        try:
            brief = llm_brief(shortlist, categories, now, max_items, window_hours)
        except Exception as exc:
            fallback_reason = str(exc)
            LOGGER.warning("LLM brief failed; falling back to basic translation mode: %s", truncate(str(exc), 240))
    if brief is None:
        selected = select_fallback(
            shortlist, categories, max_items=min(max_items, 10)
        )
        brief = fallback_brief(selected, categories, window_hours, fallback_reason)
    return brief, shortlist, succeeded, failed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "sources.json",
        help="Path to sources.json",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("reports"),
        help="Directory for the Markdown and JSON archive",
    )
    parser.add_argument("--dry-run", action="store_true", help="Do not push to Feishu")
    parser.add_argument("--no-llm", action="store_true", help="Skip model screening")
    parser.add_argument(
        "--now",
        default="",
        help="Override current time with ISO-8601 (intended for tests)",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=int(os.getenv("MAX_ITEMS", "12")),
        help="Maximum number of brief items",
    )
    parser.add_argument(
        "--primary-lookback-hours",
        type=float,
        default=float(os.getenv("PRIMARY_LOOKBACK_HOURS", "30")),
    )
    parser.add_argument(
        "--max-lookback-hours",
        type=float,
        default=float(os.getenv("MAX_LOOKBACK_HOURS", "72")),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    args = parse_args(argv)
    now = parse_datetime(args.now) if args.now else dt.datetime.now(UTC)
    if now is None:
        LOGGER.error("Invalid --now value")
        return 2
    config = json.loads(args.config.read_text(encoding="utf-8"))
    try:
        brief, _, succeeded, failed = build_brief(
            config,
            now,
            no_llm=args.no_llm,
            max_items=max(1, min(15, args.max_items)),
            primary_lookback_hours=args.primary_lookback_hours,
            max_lookback_hours=max(args.primary_lookback_hours, args.max_lookback_hours),
        )
    except Exception as exc:
        LOGGER.error("Brief generation failed: %s", exc)
        return 1

    archive_markdown = render_archive(brief, now)
    dated_path, _ = save_outputs(args.output_dir, brief, archive_markdown, now)
    LOGGER.info(
        "Report ready: %s | mode=%s | items=%d | sources ok=%d failed=%d",
        dated_path,
        brief["mode"],
        len(brief.get("items") or []),
        succeeded,
        failed,
    )
    if args.dry_run:
        LOGGER.info("Dry run: skipped Feishu delivery")
        return 0

    webhook = os.getenv("FEISHU_WEBHOOK", "").strip()
    if not webhook:
        LOGGER.error("FEISHU_WEBHOOK is not configured")
        return 2
    secret = os.getenv("FEISHU_WEBHOOK_SECRET", "").strip()
    title = f"AI 技术日报 · {now.astimezone(CST).strftime('%Y-%m-%d')}"
    feishu_markdown = render_feishu_markdown(brief, now)
    try:
        send_feishu_card(webhook, title, feishu_markdown, secret=secret)
    except Exception as exc:
        LOGGER.error("Feishu delivery failed: %s", exc)
        return 1
    LOGGER.info("Feishu delivery succeeded")
    return 0


if __name__ == "__main__":
    sys.exit(main())
