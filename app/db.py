"""SQLite 访问层：建表、旧库迁移、连接与事务。"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .textutil import is_actionable_category, normalize_category

_FEED_ITEMS_DDL = """
CREATE TABLE IF NOT EXISTS feed_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guid TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    kicker TEXT,
    category TEXT,
    actionable INTEGER NOT NULL DEFAULT 0,
    body_md TEXT,
    summary TEXT,
    source_url TEXT,
    image_url TEXT,
    image_path TEXT,
    avatar_url TEXT,
    avatar_path TEXT,
    stats_json TEXT,
    why_shown TEXT,
    content_hash TEXT,
    source_updated_at TEXT,
    published_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_IMAGE_JOBS_DDL = """
CREATE TABLE IF NOT EXISTS image_jobs (
    guid TEXT NOT NULL REFERENCES feed_items(guid) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'image' CHECK (kind IN ('image', 'avatar')),
    url TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    last_error TEXT,
    PRIMARY KEY (guid, kind)
);
"""

SCHEMA = (
    _FEED_ITEMS_DDL
    + _IMAGE_JOBS_DDL
    + """
CREATE INDEX IF NOT EXISTS idx_feed_items_published ON feed_items (published_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_feed_items_category ON feed_items (category);
"""
)

# 旧库升级：CREATE TABLE IF NOT EXISTS 不会补列，这里按需 ALTER TABLE。
_FEED_ITEM_MIGRATIONS: dict[str, str] = {
    "actionable": "INTEGER NOT NULL DEFAULT 0",
    "avatar_url": "TEXT",
    "avatar_path": "TEXT",
    "stats_json": "TEXT",
    "why_shown": "TEXT",
    "content_hash": "TEXT",
    "source_updated_at": "TEXT",
}


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=8000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _migrate(self, conn: sqlite3.Connection) -> None:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(feed_items)")}
        for name, decl in _FEED_ITEM_MIGRATIONS.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE feed_items ADD COLUMN {name} {decl}")

        # 分类标签收敛为四类；行动类标记在收敛前按原始分类计算，此后随行保存。
        rows = conn.execute("SELECT id, category, actionable FROM feed_items").fetchall()
        for row in rows:
            raw_category = row["category"]
            new_category = normalize_category(raw_category)
            new_actionable = 1 if (row["actionable"] or is_actionable_category(raw_category)) else 0
            if new_category != raw_category or new_actionable != row["actionable"]:
                conn.execute(
                    "UPDATE feed_items SET category = ?, actionable = ? WHERE id = ?",
                    (new_category, new_actionable, row["id"]),
                )

        job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(image_jobs)")}
        # 旧版 image_jobs 只有图片任务（guid 主键 + image_url）；无损迁移为 (guid, kind)。
        if job_columns and "url" not in job_columns and "image_url" in job_columns:
            conn.execute("ALTER TABLE image_jobs RENAME TO image_jobs_legacy")
            conn.execute(_IMAGE_JOBS_DDL)
            conn.execute(
                "INSERT OR IGNORE INTO image_jobs (guid, kind, url, attempts, next_attempt_at, last_error) "
                "SELECT guid, 'image', image_url, attempts, next_attempt_at, last_error FROM image_jobs_legacy"
            )
            conn.execute("DROP TABLE image_jobs_legacy")

    def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA)
            self._migrate(conn)
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()
