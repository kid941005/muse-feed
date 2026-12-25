from __future__ import annotations

import base64
import hashlib
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.images import (
    MAX_BYTES,
    decode_image_base64,
    remove_image_if_unreferenced,
    sniff_image_ext,
    store_upload,
    upload_filename,
    validate_upload,
)
from app.main import create_app
from conftest import INGEST_TOKEN, PNG_BYTES, fake_image_fetcher, item, make_settings, push

PNG = bytes([137, 80, 78, 71, 13, 10, 26, 10]) + b"png-body"
JPEG = bytes([255, 216, 255, 224]) + b"jpg-body"
GIF = b"GIF89a" + b"gif-body"
WEBP = b"RIFF" + bytes(4) + b"WEBP" + b"webp-body"
ICO = bytes([0, 0, 1, 0, 1, 0]) + b"ico-body"
BMP = b"BM" + bytes(20)
STAMP = "2026-12-25T00:00:00.000000+00:00"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def test_sniff_and_decode_base64_variants():
    assert sniff_image_ext(PNG) == "png"
    assert sniff_image_ext(JPEG) == "jpg"
    assert sniff_image_ext(GIF) == "gif"
    assert sniff_image_ext(WEBP) == "webp"
    assert sniff_image_ext(ICO) == "ico"
    assert sniff_image_ext(BMP) is None
    assert sniff_image_ext(b"") is None
    assert sniff_image_ext(b"<svg></svg>") is None

    raw = b64(PNG)
    assert decode_image_base64(raw) == PNG
    assert decode_image_base64("data:image/png;base64," + raw) == PNG
    assert decode_image_base64("DATA:image/png;base64," + raw) == PNG
    assert decode_image_base64(raw.rstrip("=")) == PNG
    assert decode_image_base64(" \n" + raw[:8] + "\n " + raw[8:] + "\r\n") == PNG
    for bad in ("", "   ", "A", "not-base64!!!", "data:image/png," + raw, "data:image/png;base64,", 123, None):
        with pytest.raises(ValueError):
            decode_image_base64(bad)


def test_validate_upload_formats_and_limits():
    assert validate_upload(b64(PNG), "image") == (PNG, "png")
    assert validate_upload(b64(JPEG), "image") == (JPEG, "jpg")
    assert validate_upload(b64(GIF), "image") == (GIF, "gif")
    assert validate_upload(b64(WEBP), "image") == (WEBP, "webp")
    with pytest.raises(ValueError):
        validate_upload(b64(ICO), "image")
    assert validate_upload(b64(ICO), "avatar") == (ICO, "ico")
    assert validate_upload(b64(PNG), "avatar") == (PNG, "png")
    for bad in (BMP, b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", b"text"):
        with pytest.raises(ValueError):
            validate_upload(b64(bad), "image")
        with pytest.raises(ValueError):
            validate_upload(b64(bad), "avatar")
    with pytest.raises(ValueError):
        validate_upload(b64(PNG), "image", max_bytes=len(PNG) - 1)
    with pytest.raises(ValueError):
        validate_upload(b64(PNG), "unknown")
    assert MAX_BYTES == 10 * 1024 * 1024
    oversized = PNG + bytes(MAX_BYTES - len(PNG) + 1)
    with pytest.raises(ValueError):
        validate_upload(b64(oversized), "image")


def test_store_upload_sha1_filename_and_atomic_write(tmp_path):
    images_dir = tmp_path / "images"
    expected_name = hashlib.sha1(PNG).hexdigest() + ".png"
    assert upload_filename(PNG, "png") == expected_name
    name, rel = store_upload(images_dir, PNG, "png")
    assert name == expected_name and rel == "images/" + expected_name
    assert (images_dir / expected_name).read_bytes() == PNG
    # 幂等复用且不残留临时文件
    name2, rel2 = store_upload(images_dir, PNG, "png")
    assert (name2, rel2) == (name, rel)
    assert [p.name for p in images_dir.iterdir()] == [expected_name]


def test_remove_unreferenced_checks_image_and_avatar_and_traversal(tmp_path):
    db = Database(tmp_path / "feed.db")
    db.init()
    images = tmp_path / "images"
    images.mkdir()
    filename = "a" * 40 + ".png"
    rel = "images/" + filename
    target = images / filename
    target.write_bytes(PNG)
    (tmp_path / "feed.db").exists()
    with db.write() as conn:
        for guid, col in (("g1", "image_path"), ("g2", "avatar_path")):
            conn.execute(
                f"INSERT INTO feed_items (guid, title, published_at, created_at, updated_at, {col}) VALUES (?,?,?,?,?,?)",
                (guid, "t", STAMP, STAMP, STAMP, rel),
            )
    remove_image_if_unreferenced(db, images, rel)
    assert target.exists()
    with db.write() as conn:
        conn.execute("DELETE FROM feed_items WHERE guid = 'g1'")
    remove_image_if_unreferenced(db, images, rel)
    assert target.exists()
    with db.write() as conn:
        conn.execute("DELETE FROM feed_items WHERE guid = 'g2'")
    remove_image_if_unreferenced(db, images, rel)
    assert not target.exists()
    # 非 images/ 路径与越界文件名一律不动
    remove_image_if_unreferenced(db, images, "images/../feed.db")
    assert (tmp_path / "feed.db").exists()


def test_legacy_database_migrates_in_place_and_serves(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "feed.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE feed_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guid TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            kicker TEXT,
            category TEXT,
            body_md TEXT,
            summary TEXT,
            source_url TEXT,
            image_url TEXT,
            image_path TEXT,
            published_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX idx_feed_items_published ON feed_items (published_at DESC, id DESC);
        CREATE INDEX idx_feed_items_category ON feed_items (category);
        CREATE TABLE image_jobs (
            guid TEXT PRIMARY KEY REFERENCES feed_items(guid) ON DELETE CASCADE,
            image_url TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at REAL NOT NULL DEFAULT 0,
            last_error TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO feed_items (guid, title, kicker, category, body_md, summary, source_url, image_url, image_path, published_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("old-1", "旧库条目", "旧眉题", "论文", "旧正文", "旧摘要", "https://example.com/old", "https://example.com/pic.png", None, STAMP, STAMP, STAMP),
    )
    conn.execute(
        "INSERT INTO image_jobs (guid, image_url, attempts, next_attempt_at, last_error) VALUES (?,?,?,?,?)",
        ("old-1", "https://example.com/pic.png", 2, 0.0, "timeout"),
    )
    conn.commit()
    conn.close()

    # 直接调用 init：校验列与任务表迁移
    db = Database(db_path)
    db.init()
    db.init()  # 幂等
    with db.read() as c:
        cols = {row["name"] for row in c.execute("PRAGMA table_info(feed_items)")}
        assert {"actionable", "avatar_url", "avatar_path", "stats_json", "why_shown", "content_hash", "source_updated_at"} <= cols
        job_cols = [row["name"] for row in c.execute("PRAGMA table_info(image_jobs)")]
        assert job_cols == ["guid", "kind", "url", "attempts", "next_attempt_at", "last_error"]
        job = c.execute("SELECT * FROM image_jobs WHERE guid='old-1'").fetchone()
        assert job["kind"] == "image" and job["url"] == "https://example.com/pic.png"
        assert job["attempts"] == 2 and job["last_error"] == "timeout"
        row = c.execute("SELECT * FROM feed_items WHERE guid='old-1'").fetchone()
        assert row["title"] == "旧库条目" and row["image_path"] is None and row["content_hash"] is None
        # 旧库分类自动收敛，原论文不是行动类
        assert row["category"] == "前沿趋势" and row["actionable"] == 0
        assert not c.execute("SELECT name FROM sqlite_master WHERE name='image_jobs_legacy'").fetchone()

    # 用旧库启动应用：迁移后的待下载任务被 worker 恢复并缓存
    settings = make_settings(tmp_path, data_dir=data_dir)
    calls = {"n": 0}

    def fetch(url, *, timeout=10.0, max_bytes=0):
        calls["n"] += 1
        return PNG_BYTES, "image/png"

    app = create_app(settings, image_fetcher=fetch, image_retry_base=0.01)
    with TestClient(app) as client:
        deadline = time.time() + 5
        got = None
        while time.time() < deadline:
            entries = client.get("/api/v1/feed/items").json()["items"]
            if entries and entries[0]["image_url"]:
                got = entries[0]
                break
            time.sleep(0.03)
        assert got is not None and calls["n"] == 1
        expected = hashlib.sha1(b"https://example.com/pic.png").hexdigest() + ".png"
        assert got["image_url"] == "/media/" + expected
        assert got["title"] == "旧库条目" and got["kicker"] == "旧眉题"
        assert got["stats"] == [] and got["why_shown"] is None and got["avatar_url"] is None
        assert got["content_hash"] is None and got["body_long"] is False and got["actionable"] is False
        assert client.get("/").status_code == 200

        # 旧 guid 用新格式 hash 更新：升级后覆盖逻辑生效
        new_image = bytes([137, 80, 78, 71, 13, 10, 26, 10]) + b"upgraded"
        r = push(client, [item("old-1", title="升级后标题", category="选型", body_md="新正文", content_hash="new-hash", image_base64=b64(new_image), why_shown="新理由", stats=[{"label": "a", "value": "b"}])])
        assert r.status_code == 200 and r.json()["updated"] == 1
        after = client.get("/api/v1/feed/items").json()["items"][0]
        assert after["title"] == "升级后标题" and after["content_hash"] == "new-hash"
        assert after["category"] == "产品动态"
        assert after["image_url"] == "/media/" + hashlib.sha1(new_image).hexdigest() + ".png"
        assert after["actionable"] is True and after["why_shown"] == "新理由"
        assert not (data_dir / "images" / expected).exists()
