"""推送入库：字段规范化、幂等 upsert 演算与落库。"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from .db import Database
from .textutil import clean_http_url, format_utc, now_iso, parse_published_at, truncate

MAX_BATCH = 50
TITLE_MAX = 500
KICKER_MAX = 200
CATEGORY_MAX = 100

# 已存在条目只允许补空的字段；title / published_at 不因补推改动。
FILLABLE_FIELDS = (
    "kicker",
    "category",
    "body_md",
    "summary",
    "source_url",
    "image_url",
    "avatar_url",
)


class IngestValidationError(ValueError):
    """整批拒绝的校验错误；消息可直接返回给调用方，指出第几条哪个字段。"""


def _optional_text(raw: object, *, limit: int | None = None) -> str | None:
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None
    if limit is not None:
        value = truncate(value, limit)
    return value


def _optional_body(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    return raw


def _optional_url(raw: object) -> str | None:
    return clean_http_url(raw)


def normalize_item(raw: object, index: int) -> dict:
    """校验并规范化单条推送；index 为 1 起始的批内序号，用于错误定位。"""
    where = f"第 {index} 条"
    if not isinstance(raw, dict):
        raise IngestValidationError(f"{where}必须是 JSON 对象")
    for name in ("guid", "title", "published_at"):
        if raw.get(name) is None:
            raise IngestValidationError(f"{where}缺少必填字段 {name}")
    guid = raw["guid"]
    if not isinstance(guid, str) or not guid.strip():
        raise IngestValidationError(f"{where}的 guid 必须是非空字符串")
    title = raw["title"]
    if not isinstance(title, str) or not title.strip():
        raise IngestValidationError(f"{where}的 title 必须是非空字符串")
    try:
        published = parse_published_at(raw["published_at"])
    except ValueError as exc:
        raise IngestValidationError(f"{where}的 published_at 不合法：{exc}") from exc
    return {
        "guid": guid.strip(),
        "title": truncate(title.strip(), TITLE_MAX),
        "kicker": _optional_text(raw.get("kicker"), limit=KICKER_MAX),
        "category": _optional_text(raw.get("category"), limit=CATEGORY_MAX),
        "body_md": _optional_body(raw.get("body_md")),
        "summary": _optional_text(raw.get("summary")),
        "source_url": _optional_url(raw.get("source_url")),
        "image_url": _optional_url(raw.get("image_url")),
        "avatar_url": _optional_url(raw.get("avatar_url")),
        "published_at": format_utc(published),
    }


@dataclass
class IngestPlan:
    results: list[dict] = field(default_factory=list)
    created_rows: list[dict] = field(default_factory=list)
    updates: list[tuple[str, dict]] = field(default_factory=list)
    # 本次 created/updated 的条目最终状态（guid -> 行），用于提交后入队图片下载
    final_rows: dict[str, dict] = field(default_factory=dict)


def _load_existing(conn: sqlite3.Connection, guids: list[str]) -> dict[str, dict]:
    existing: dict[str, dict] = {}
    unique = list(dict.fromkeys(guids))
    for start in range(0, len(unique), 400):
        chunk = unique[start : start + 400]
        placeholders = ",".join("?" for _ in chunk)
        for row in conn.execute(f"SELECT * FROM feed_items WHERE guid IN ({placeholders})", chunk):
            existing[row["guid"]] = dict(row)
    return existing


def _plan_ingest(existing: dict[str, dict], items: list[dict], now: str) -> IngestPlan:
    """在内存快照上按顺序演算；dry_run 与正式推送共用同一套规则。"""
    plan = IngestPlan()
    for item in items:
        guid = item["guid"]
        row = existing.get(guid)
        if row is None:
            new_row = {**item, "id": None, "image_path": None, "created_at": now, "updated_at": now}
            existing[guid] = new_row
            plan.created_rows.append(new_row)
            plan.final_rows[guid] = new_row
            plan.results.append({"guid": guid, "status": "created", "id": None})
            continue
        changed: dict[str, str] = {}
        for name in FILLABLE_FIELDS:
            incoming = item.get(name)
            if incoming is None:
                continue
            current = row.get(name)
            if current is None or (isinstance(current, str) and current == ""):
                changed[name] = incoming
        if changed:
            row.update(changed)
            row["updated_at"] = now
            plan.updates.append((guid, changed))
            plan.final_rows[guid] = row
            plan.results.append({"guid": guid, "status": "updated", "id": row["id"]})
        else:
            plan.results.append({"guid": guid, "status": "duplicated", "id": row["id"]})
    return plan


def _receipt(plan: IngestPlan) -> dict:
    counts = {"created": 0, "updated": 0, "duplicated": 0}
    for result in plan.results:
        counts[result["status"]] += 1
    return {
        "created": counts["created"],
        "updated": counts["updated"],
        "duplicated": counts["duplicated"],
        "results": plan.results,
    }


def ingest(db: Database, raw_items: list, *, dry_run: bool = False) -> tuple[dict, list[tuple[str, str]]]:
    """整批入库或 dry-run 演算。返回 (回执, 需要下载图片的 (guid, image_url) 列表)。

    - 任一必填字段缺失/非法 → 抛 IngestValidationError，整批不落库。
    - dry_run 不写库、不入队图片，created 的 id 为 null。
    - 正式写入在单个 BEGIN IMMEDIATE 事务内完成：快照读取 + 演算 + 落库串行化。
    """
    if len(raw_items) > MAX_BATCH:
        raise IngestValidationError(f"单批最多 {MAX_BATCH} 条，当前 {len(raw_items)} 条")
    items = [normalize_item(raw, index) for index, raw in enumerate(raw_items, 1)]
    guids = [item["guid"] for item in items]

    if dry_run:
        with db.read() as conn:
            existing = _load_existing(conn, guids)
            plan = _plan_ingest(existing, items, now_iso())
        return _receipt(plan), []

    with db.write() as conn:
        existing = _load_existing(conn, guids)
        now = now_iso()
        plan = _plan_ingest(existing, items, now)
        created_ids: dict[str, int] = {}
        for row in plan.created_rows:
            cursor = conn.execute(
                "INSERT INTO feed_items (guid, title, kicker, category, body_md, summary, source_url, "
                "image_url, image_path, avatar_url, published_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["guid"], row["title"], row["kicker"], row["category"], row["body_md"],
                    row["summary"], row["source_url"], row["image_url"], None, row["avatar_url"],
                    row["published_at"], now, now,
                ),
            )
            new_id = cursor.lastrowid
            created_ids[row["guid"]] = new_id
            row["id"] = new_id
        for guid, changed in plan.updates:
            names = list(changed.keys())
            sql = (
                "UPDATE feed_items SET "
                + ", ".join(f"{name} = ?" for name in names)
                + ", updated_at = ? WHERE guid = ?"
            )
            conn.execute(sql, [changed[name] for name in names] + [now, guid])
        # 批内先建后补/重复的结果也指向新生成的真实 id
        for result in plan.results:
            if result["guid"] in created_ids:
                result["id"] = created_ids[result["guid"]]

    image_jobs: list[tuple[str, str]] = []
    for guid, row in plan.final_rows.items():
        image_url = row.get("image_url")
        if image_url and not row.get("image_path"):
            image_jobs.append((guid, image_url))
    return _receipt(plan), image_jobs
