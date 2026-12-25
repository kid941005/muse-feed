"""推送入库：字段规范化、base64 直传、content_hash 更新同步、幂等 upsert 与任务入队。"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from .db import Database
from .images import remove_image_if_unreferenced, store_upload, upload_filename, validate_upload
from .textutil import (
    SUMMARY_LIMIT,
    clean_http_url,
    derive_summary,
    format_utc,
    is_actionable_category,
    markdown_to_text,
    normalize_category,
    now_iso,
    parse_published_at,
    truncate,
)

MAX_BATCH = 50
TITLE_MAX = 500
KICKER_MAX = 200
CATEGORY_MAX = 100

# 旧格式（无 content_hash）或 hash 相同：只允许补空，不覆盖已有非空字段。
# title / published_at 永不因补推改动。
FILLABLE_FIELDS = (
    "kicker",
    "category",
    "actionable",
    "body_md",
    "summary",
    "source_url",
    "stats_json",
    "why_shown",
    "content_hash",
    "source_updated_at",
)

# content_hash 变化时覆盖的标量字段（published_at 永不改）。
OVERWRITE_FIELDS = (
    "title",
    "kicker",
    "category",
    "actionable",
    "body_md",
    "summary",
    "source_url",
    "stats_json",
    "why_shown",
    "content_hash",
    "source_updated_at",
)

_MEDIA: tuple[tuple[str, str, str, str], ...] = (
    ("image", "image_url", "image_path", "_image_upload"),
    ("avatar", "avatar_url", "avatar_path", "_avatar_upload"),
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


def _optional_summary(raw: object, body_md: str | None) -> str | None:
    """summary 存纯文本 ≤600 字；未提供时从正文派生。"""
    if isinstance(raw, str) and raw.strip():
        plain = markdown_to_text(raw) or raw.strip()
        return truncate(plain, SUMMARY_LIMIT)
    return derive_summary(body_md)


def _optional_source_updated_at(raw: object) -> str | None:
    if raw is None:
        return None
    try:
        return format_utc(parse_published_at(raw))
    except ValueError:
        return None


def _normalize_stats(raw: object) -> str | None:
    """stats: [{label, value}, ...] → 紧凑 JSON；非法项跳过，无有效项存 NULL。"""
    if not isinstance(raw, list):
        return None
    pairs: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        label = entry.get("label")
        value = entry.get("value")
        if isinstance(label, bool) or isinstance(value, bool):
            continue
        if not isinstance(label, (str, int, float)) or not isinstance(value, (str, int, float)):
            continue
        label_text = str(label).strip()
        value_text = str(value).strip()
        if not label_text or not value_text:
            continue
        pairs.append({"label": label_text, "value": value_text})
    if not pairs:
        return None
    return json.dumps(pairs, ensure_ascii=False, separators=(",", ":"))


def _is_provided_base64(raw: object) -> bool:
    """None / 空串 / 纯空白视为未提供；非空字符串或其它类型视为已提供。"""
    if raw is None:
        return False
    if isinstance(raw, str) and not raw.strip():
        return False
    return True


def _normalize_media(raw: dict, url_key: str, b64_key: str, kind: str) -> tuple[str | None, tuple[bytes, str] | None, bool]:
    """返回 (url, upload, rejected)。

    - 未提供 base64：url 正常清洗，保留外链下载。
    - 提供了 base64 且合法：upload 优先，url 仍保留（若合法）。
    - 提供了 base64 但非法：只拒该媒体字段，url 置空且标记 rejected，不回退下载。
    """
    url = _optional_url(raw.get(url_key))
    raw_b64 = raw.get(b64_key)
    if not _is_provided_base64(raw_b64):
        return url, None, False
    if isinstance(raw_b64, str):
        try:
            data, ext = validate_upload(raw_b64, kind)
            return url, (data, ext), False
        except ValueError:
            return None, None, True
    return None, None, True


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
    body_md = _optional_body(raw.get("body_md"))
    image_url, image_upload, image_rejected = _normalize_media(raw, "image_url", "image_base64", "image")
    avatar_url, avatar_upload, avatar_rejected = _normalize_media(raw, "avatar_url", "avatar_base64", "avatar")
    raw_category = _optional_text(raw.get("category"), limit=CATEGORY_MAX)
    # 行动类标记按原始分类计算（如“待核信息”“选型决策”），随后分类标签收敛为四类。
    actionable = 1 if is_actionable_category(raw_category) else 0
    category = normalize_category(raw_category)
    return {
        "guid": guid.strip(),
        "title": truncate(title.strip(), TITLE_MAX),
        "kicker": _optional_text(raw.get("kicker"), limit=KICKER_MAX),
        "category": category,
        "actionable": actionable,
        "body_md": body_md,
        "summary": _optional_summary(raw.get("summary"), body_md),
        "source_url": _optional_url(raw.get("source_url")),
        "image_url": image_url,
        "avatar_url": avatar_url,
        "stats_json": _normalize_stats(raw.get("stats")),
        "why_shown": _optional_text(raw.get("why_shown")),
        "content_hash": _optional_text(raw.get("content_hash")),
        "source_updated_at": _optional_source_updated_at(raw.get("source_updated_at")),
        "published_at": format_utc(published),
        "_image_upload": image_upload,
        "_image_rejected": image_rejected,
        "_avatar_upload": avatar_upload,
        "_avatar_rejected": avatar_rejected,
    }


@dataclass
class IngestPlan:
    results: list[dict] = field(default_factory=list)
    created_rows: list[dict] = field(default_factory=list)
    updates: list[tuple[str, dict]] = field(default_factory=list)
    # 本次 created/updated 的条目最终状态（guid -> 行）
    final_rows: dict[str, dict] = field(default_factory=dict)
    # 实际采用的 base64 上传：rel_path -> (bytes, ext)，正式写入时才落盘
    uploads: dict[str, tuple[bytes, str]] = field(default_factory=dict)
    # 被覆盖/替换掉的旧本地文件，提交后按引用计数清理
    old_paths: set[str] = field(default_factory=set)


def _load_existing(conn: sqlite3.Connection, guids: list[str]) -> dict[str, dict]:
    existing: dict[str, dict] = {}
    unique = list(dict.fromkeys(guids))
    for start in range(0, len(unique), 400):
        chunk = unique[start : start + 400]
        placeholders = ",".join("?" for _ in chunk)
        for row in conn.execute(f"SELECT * FROM feed_items WHERE guid IN ({placeholders})", chunk):
            existing[row["guid"]] = dict(row)
    return existing


def _stage_upload(plan: IngestPlan, upload: tuple[bytes, str]) -> str:
    data, ext = upload
    filename = upload_filename(data, ext)
    rel_path = f"images/{filename}"
    plan.uploads[rel_path] = (data, ext)
    return rel_path


def _result(guid: str, status: str, item_id: int | None, item: dict) -> dict:
    result: dict = {"guid": guid, "status": status, "id": item_id}
    if item.get("_image_rejected"):
        result["image_rejected"] = True
    if item.get("_avatar_rejected"):
        result["avatar_rejected"] = True
    return result


def _plan_ingest(existing: dict[str, dict], items: list[dict], now: str) -> IngestPlan:
    """在内存快照上按顺序演算；dry_run 与正式推送共用同一套规则。"""
    plan = IngestPlan()
    for item in items:
        guid = item["guid"]
        row = existing.get(guid)
        if row is None:
            new_row = {
                **item,
                "id": None,
                "image_path": None,
                "avatar_path": None,
                "created_at": now,
                "updated_at": now,
            }
            for _, _, path_key, upload_key in _MEDIA:
                upload = item.get(upload_key)
                if upload is not None:
                    new_row[path_key] = _stage_upload(plan, upload)
                new_row.pop(upload_key, None)
            existing[guid] = new_row
            plan.created_rows.append(new_row)
            plan.final_rows[guid] = new_row
            plan.results.append(_result(guid, "created", None, item))
            continue

        incoming_hash = item.get("content_hash")
        old_hash = row.get("content_hash")
        if incoming_hash is not None and incoming_hash != old_hash:
            # 内容指纹变化：覆盖更新（published_at 不动）。
            changed: dict = {}
            for name in OVERWRITE_FIELDS:
                incoming = item.get(name)
                if row.get(name) != incoming:
                    changed[name] = incoming
            for _, url_key, path_key, upload_key in _MEDIA:
                upload = item.get(upload_key)
                old_url = row.get(url_key)
                old_path = row.get(path_key)
                incoming_url = item.get(url_key)
                if upload is not None:
                    new_path: str | None = _stage_upload(plan, upload)
                    new_url = incoming_url
                else:
                    new_url = incoming_url
                    if incoming_url is not None and incoming_url == old_url and old_path:
                        new_path = old_path
                    else:
                        new_path = None
                if new_url != old_url or new_path != old_path:
                    changed[url_key] = new_url
                    changed[path_key] = new_path
                    if old_path and old_path != new_path:
                        plan.old_paths.add(old_path)
            if changed:
                row.update(changed)
                row["updated_at"] = now
                plan.updates.append((guid, changed))
                plan.final_rows[guid] = row
                plan.results.append(_result(guid, "updated", row["id"], item))
            else:
                plan.results.append(_result(guid, "duplicated", row["id"], item))
            continue

        # 无 content_hash 的旧格式推送，或 hash 相同：只补空字段与缺失媒体。
        changed = {}
        for name in FILLABLE_FIELDS:
            incoming = item.get(name)
            if incoming is None:
                continue
            current = row.get(name)
            if name == "actionable":
                # 0 是已保存的有效值；只有本次同时为空分类补上标签时，才同步写入派生的行动标记。
                if "category" in changed:
                    changed[name] = incoming
                continue
            if current is None or (isinstance(current, str) and current == ""):
                changed[name] = incoming
        for _, url_key, path_key, upload_key in _MEDIA:
            old_path = row.get(path_key)
            if old_path:
                continue  # 已有本地缓存，忽略新图
            old_url = row.get(url_key)
            upload = item.get(upload_key)
            if upload is not None:
                changed[path_key] = _stage_upload(plan, upload)
                new_url = old_url if old_url else item.get(url_key)
                if new_url != old_url:
                    changed[url_key] = new_url
            else:
                incoming_url = item.get(url_key)
                if incoming_url and not old_url:
                    changed[url_key] = incoming_url
        if changed:
            row.update(changed)
            row["updated_at"] = now
            plan.updates.append((guid, changed))
            plan.final_rows[guid] = row
            plan.results.append(_result(guid, "updated", row["id"], item))
        else:
            plan.results.append(_result(guid, "duplicated", row["id"], item))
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


def _sync_jobs(conn: sqlite3.Connection, plan: IngestPlan, now_ts: float) -> list[tuple[str, str, str]]:
    """按最终行同步 image_jobs：无图/已有本地路径→删任务；有外链无路径→保留或新建并返回待通知任务。"""
    affected = list(plan.final_rows.keys())
    pending: list[tuple[str, str, str]] = []
    for start in range(0, len(affected), 400):
        chunk = affected[start : start + 400]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT guid, image_url, image_path, avatar_url, avatar_path FROM feed_items WHERE guid IN ({placeholders})",
            chunk,
        ).fetchall()
        for row in rows:
            guid = row["guid"]
            for kind, url_col, path_col in (
                ("image", "image_url", "image_path"),
                ("avatar", "avatar_url", "avatar_path"),
            ):
                url = row[url_col]
                path = row[path_col]
                if not url or path:
                    conn.execute("DELETE FROM image_jobs WHERE guid = ? AND kind = ?", (guid, kind))
                    continue
                conn.execute(
                    "DELETE FROM image_jobs WHERE guid = ? AND kind = ? AND url <> ?", (guid, kind, url)
                )
                conn.execute(
                    "INSERT OR IGNORE INTO image_jobs (guid, kind, url, attempts, next_attempt_at) "
                    "VALUES (?, ?, ?, 0, ?)",
                    (guid, kind, url, now_ts),
                )
                pending.append((guid, kind, url))
    return pending


def ingest(
    db: Database,
    raw_items: list,
    *,
    dry_run: bool = False,
    images_dir: Path | None = None,
) -> tuple[dict, list[tuple[str, str, str]]]:
    """整批入库或 dry-run 演算。返回 (回执, 待通知下载的 (guid, kind, url) 列表)。

    - 任一必填字段缺失/非法 → 抛 IngestValidationError，整批不落库。
    - base64 单字段校验失败不影响整条/整批入库，仅在回执标记 image_rejected/avatar_rejected。
    - dry_run 不写库、不写文件、不入队，created 的 id 为 null。
    - 正式写入在单个 BEGIN IMMEDIATE 事务内完成：快照读取 + 演算 + 落盘 + 落库 + 任务同步。
    """
    if len(raw_items) > MAX_BATCH:
        raise IngestValidationError(f"单批最多 {MAX_BATCH} 条，当前 {len(raw_items)} 条")
    items = [normalize_item(raw, index) for index, raw in enumerate(raw_items, 1)]
    guids = [item["guid"] for item in items]
    images_dir = Path(images_dir) if images_dir is not None else db.path.parent / "images"

    if dry_run:
        with db.read() as conn:
            existing = _load_existing(conn, guids)
            plan = _plan_ingest(existing, items, now_iso())
        return _receipt(plan), []

    written: list[str] = []
    try:
        with db.write() as conn:
            existing = _load_existing(conn, guids)
            now = now_iso()
            plan = _plan_ingest(existing, items, now)
            for rel_path, (data, ext) in plan.uploads.items():
                _, stored_rel = store_upload(images_dir, data, ext)
                written.append(stored_rel)
                assert stored_rel == rel_path
            created_ids: dict[str, int] = {}
            for row in plan.created_rows:
                cursor = conn.execute(
                    "INSERT INTO feed_items (guid, title, kicker, category, actionable, body_md, summary, source_url, "
                    "image_url, image_path, avatar_url, avatar_path, stats_json, why_shown, content_hash, "
                    "source_updated_at, published_at, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        row["guid"], row["title"], row["kicker"], row["category"], row["actionable"], row["body_md"],
                        row["summary"], row["source_url"], row["image_url"], row["image_path"],
                        row["avatar_url"], row["avatar_path"], row["stats_json"], row["why_shown"],
                        row["content_hash"], row["source_updated_at"], row["published_at"], now, now,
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
            pending = _sync_jobs(conn, plan, time.time())
    except BaseException:
        for rel_path in set(written):
            try:
                remove_image_if_unreferenced(db, images_dir, rel_path)
            except Exception:
                pass
        raise

    for rel_path in set(plan.uploads.keys()) | set(plan.old_paths):
        remove_image_if_unreferenced(db, images_dir, rel_path)
    return _receipt(plan), pending
