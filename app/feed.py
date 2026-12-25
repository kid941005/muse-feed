"""信息流查询、条目序列化与 RSS 2.0 生成。"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

from .db import Database
from .images import is_valid_media_filename, mime_for_filename
from .textutil import (
    category_icon,
    derive_summary,
    format_utc,
    full_time,
    initial_char,
    is_actionable_category,
    markdown_to_html,
    markdown_to_text,
    parse_stored_utc,
    relative_time,
    source_domain,
    utc_now,
)

DEFAULT_LIMIT = 30
MAX_LIMIT = 100
RSS_LIMIT = 100
CURSOR_SEP = "|"

CONTENT_NS = "http://purl.org/rss/1.0/modules/content/"
ATOM_NS = "http://www.w3.org/2005/Atom"
ET.register_namespace("content", CONTENT_NS)
ET.register_namespace("atom", ATOM_NS)


class CursorError(ValueError):
    """游标格式非法。"""


def encode_cursor(published_at: str, item_id: int) -> str:
    return f"{published_at}{CURSOR_SEP}{item_id}"


def decode_cursor(cursor: str) -> tuple[str, int]:
    if not isinstance(cursor, str) or CURSOR_SEP not in cursor:
        raise CursorError("cursor 格式应为 published_at|id")
    published, _, raw_id = cursor.rpartition(CURSOR_SEP)
    published = published.strip()
    # 未对 '+' 做百分号编码的客户端会把 '+00:00' 变成 ' 00:00'，这里容错还原
    if published.endswith(" 00:00"):
        published = published[: -len(" 00:00")] + "+00:00"
    try:
        parse_stored_utc(published)
    except (ValueError, TypeError) as exc:
        raise CursorError("cursor 的时间部分不合法") from exc
    if not raw_id.isdigit() or int(raw_id) <= 0:
        raise CursorError("cursor 的 id 部分不合法")
    return published, int(raw_id)


def _escape_like(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def list_categories(db: Database) -> list[str]:
    with db.read() as conn:
        rows = conn.execute(
            "SELECT category FROM feed_items "
            "WHERE category IS NOT NULL AND TRIM(category) <> '' "
            "GROUP BY category ORDER BY COUNT(*) DESC, category ASC"
        ).fetchall()
    return [row["category"] for row in rows]


def media_url_for(image_path: str | None) -> str | None:
    if not image_path:
        return None
    parts = image_path.split("/")
    if len(parts) != 2 or parts[0] != "images" or not is_valid_media_filename(parts[1]):
        return None
    return "/media/" + parts[1]


def parse_stats(raw: str | None) -> list[dict[str, str]]:
    """stats_json → [{label, value}]；损坏或非列表一律按空处理。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, str]] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        label = entry.get("label")
        value = entry.get("value")
        if isinstance(label, str) and isinstance(value, str):
            out.append({"label": label, "value": value})
    return out


def serialize_item(row, now: datetime | None = None) -> dict:
    """数据库行 → API 条目。对外只暴露本地 /media 图片/头像地址，不暴露原始外链。"""
    now = now or utc_now()
    published = parse_stored_utc(row["published_at"])
    category = row["category"] or None
    body_md = row["body_md"]
    summary = row["summary"] or derive_summary(body_md) or ""
    body_html = markdown_to_html(body_md) if body_md else ""
    source_url = row["source_url"] or None
    stats = parse_stats(row["stats_json"])
    return {
        "id": row["id"],
        "guid": row["guid"],
        "title": row["title"],
        "kicker": row["kicker"] or None,
        "category": category,
        "body_md": body_md,
        "body_html": body_html,
        "summary": summary,
        "source_url": source_url,
        "image_url": media_url_for(row["image_path"]),
        "avatar_url": media_url_for(row["avatar_path"]),
        "stats": stats,
        "why_shown": row["why_shown"] or None,
        "content_hash": row["content_hash"] or None,
        "source_updated_at": row["source_updated_at"] or None,
        "body_long": len(markdown_to_text(body_md)) > 1200 if body_md else False,
        "actionable": is_actionable_category(category),
        "published_at": format_utc(published),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "icon": category_icon(category),
        "initial": initial_char(category, row["title"]),
        "source_domain": source_domain(source_url),
        "relative_time": relative_time(published, now),
        "full_time": full_time(published),
    }


def query_items(
    db: Database,
    *,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    category: str | None = None,
    q: str | None = None,
) -> tuple[list[dict], str | None]:
    """按 (published_at DESC, id DESC) 游标分页；返回 (items, next_cursor)。"""
    limit = max(1, min(int(limit), MAX_LIMIT))
    where: list[str] = []
    params: list[object] = []
    category = category.strip() if isinstance(category, str) else ""
    q = q.strip() if isinstance(q, str) else ""
    if category:
        where.append("category = ?")
        params.append(category)
    if q:
        pattern = _escape_like(q)
        where.append(
            "(title LIKE ? ESCAPE '\\' OR IFNULL(kicker, '') LIKE ? ESCAPE '\\' "
            "OR IFNULL(summary, '') LIKE ? ESCAPE '\\' OR IFNULL(body_md, '') LIKE ? ESCAPE '\\' "
            "OR IFNULL(category, '') LIKE ? ESCAPE '\\')"
        )
        params.extend([pattern] * 5)
    if cursor:
        published, cursor_id = decode_cursor(cursor)
        where.append("(published_at < ? OR (published_at = ? AND id < ?))")
        params.extend([published, published, cursor_id])
    sql = "SELECT * FROM feed_items"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY published_at DESC, id DESC LIMIT ?"
    params.append(limit + 1)
    with db.read() as conn:
        rows = conn.execute(sql, params).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    now = utc_now()
    items = [serialize_item(row, now) for row in rows]
    next_cursor = encode_cursor(rows[-1]["published_at"], rows[-1]["id"]) if has_more and rows else None
    return items, next_cursor


def _sub(parent: ET.Element, tag: str, text: str | None = None, attrib: dict[str, str] | None = None) -> ET.Element:
    element = ET.SubElement(parent, tag, attrib or {})
    if text is not None:
        element.text = text
    return element


def build_rss(
    items: list[dict],
    *,
    title: str,
    base_url: str,
    images_dir: Path,
    now: datetime | None = None,
) -> bytes:
    """RSS 2.0：kicker 作为副标题写入 description 首行，全文放 content:encoded，配图用本地 enclosure。"""
    base = base_url.rstrip("/")
    now = now or utc_now()
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")
    _sub(channel, "title", title)
    _sub(channel, "link", base + "/")
    _sub(channel, "description", f"{title} · Muse 动态信息流")
    _sub(channel, "language", "zh-CN")
    _sub(channel, "lastBuildDate", format_datetime(now.astimezone(timezone.utc)))
    _sub(
        channel,
        f"{{{ATOM_NS}}}link",
        attrib={"href": f"{base}/feed.xml", "rel": "self", "type": "application/rss+xml"},
    )
    for item in items:
        element = ET.SubElement(channel, "item")
        _sub(element, "title", item["title"])
        _sub(element, "link", item.get("source_url") or f"{base}/")
        _sub(element, "guid", item["guid"], {"isPermaLink": "false"})
        _sub(element, "pubDate", format_datetime(parse_stored_utc(item["published_at"])))
        if item.get("category"):
            _sub(element, "category", item["category"])
        description_parts: list[str] = []
        if item.get("kicker"):
            description_parts.append(item["kicker"])
        if item.get("summary"):
            description_parts.append(item["summary"])
        _sub(element, "description", "\n\n".join(description_parts))
        body_html = item.get("body_html") or ""
        if body_html:
            _sub(element, f"{{{CONTENT_NS}}}encoded", body_html)
        image_url = item.get("image_url")
        if image_url and image_url.startswith("/media/"):
            filename = image_url.rsplit("/", 1)[-1]
            try:
                length = (images_dir / filename).stat().st_size
            except OSError:
                length = 0
            if length > 0:
                _sub(
                    element,
                    "enclosure",
                    attrib={
                        "url": f"{base}{image_url}",
                        "length": str(length),
                        "type": mime_for_filename(filename),
                    },
                )
    return ET.tostring(rss, encoding="utf-8", xml_declaration=True)
