from __future__ import annotations

import re
import sqlite3

from app.db import Database
from conftest import item, push

STAMP = "2026-12-20T00:00:00.000000+00:00"
FOUR = ["", "友商信息", "产品动态", "终端应用", "前沿趋势"]


def _chips(html: str) -> list[str]:
    return re.findall(r'class="chip[^"]*"[^>]*data-category="([^"]*)"', html)


def test_empty_feed_still_shows_four_fixed_chips(client):
    html = client.get("/").text
    assert _chips(html) == FOUR
    assert "还没有动态" in html


def test_ingest_converges_categories_preserves_actionable_and_rss(client):
    payloads = [
        item("a", title="待核条目", category="待核信息", content_hash="h1"),
        item("b", title="论文条目", category="论文"),
        item("c", title="终端条目", category="手机散热"),
        item("d", title="友商条目", category="友商动态"),
        item("e", title="产品条目", category="压电风扇"),
        item("f", title="未知条目", category="完全未知的标签"),
        item("g", title="空分类条目", content_hash="hg"),
    ]
    r = push(client, payloads)
    assert r.status_code == 200 and r.json()["created"] == 7
    got = {
        entry["guid"]: entry
        for entry in client.get("/api/v1/feed/items", params={"limit": 100}).json()["items"]
    }
    assert (got["a"]["category"], got["a"]["actionable"], got["a"]["icon"]) == ("产品动态", True, "🚀")
    assert (got["b"]["category"], got["b"]["actionable"], got["b"]["icon"]) == ("前沿趋势", False, "🔭")
    assert (got["c"]["category"], got["c"]["actionable"], got["c"]["icon"]) == ("终端应用", False, "📱")
    assert (got["d"]["category"], got["d"]["actionable"], got["d"]["icon"]) == ("友商信息", False, "🏭")
    assert (got["e"]["category"], got["e"]["actionable"], got["e"]["icon"]) == ("产品动态", False, "🚀")
    assert (got["f"]["category"], got["f"]["actionable"], got["f"]["icon"]) == ("产品动态", False, "🚀")
    assert (got["g"]["category"], got["g"]["actionable"], got["g"]["icon"]) == (None, False, None)

    # 页面只渲染固定四类标签，不再出现旧分类名
    html = client.get("/").text
    assert _chips(html) == FOUR
    for old in ("待核信息", "压电风扇", "手机散热", "友商动态", "完全未知的标签"):
        assert f'data-category="{old}"' not in html
    assert 'data-category="产品动态"' in html

    # 旧分类 URL 参数映射到新类：激活新 chip，且只返回对应条目
    legacy_page = client.get("/", params={"category": "待核信息"}).text
    assert 'class="chip is-active" href="/?category=%E4%BA%A7%E5%93%81%E5%8A%A8%E6%80%81" data-category="产品动态" aria-current="page"' in legacy_page
    assert "待核条目" in legacy_page and "论文条目" not in legacy_page
    legacy_api = client.get("/api/v1/feed/items", params={"category": "手机散热"}).json()["items"]
    assert [entry["guid"] for entry in legacy_api] == ["c"]

    # 同 hash 只补空：旧分类不覆盖已有分类，行动类标记不变
    same = push(client, [item("a", title="待核条目", category="论文", content_hash="h1")]).json()
    assert same["duplicated"] == 1
    kept = {e["guid"]: e for e in client.get("/api/v1/feed/items").json()["items"]}["a"]
    assert (kept["category"], kept["actionable"]) == ("产品动态", True)

    # 空分类被同 hash 补推补齐时，派生的行动标记随分类一起写入；已有非行动类条目不因旧分类名被改成行动类。
    filled = push(client, [item("g", title="空分类条目", category="待核信息", content_hash="hg")]).json()
    assert filled["updated"] == 1
    got = {e["guid"]: e for e in client.get("/api/v1/feed/items").json()["items"]}
    assert (got["g"]["category"], got["g"]["actionable"]) == ("产品动态", True)
    kept_f = push(client, [item("f", title="未知条目", category="待核信息")]).json()
    assert kept_f["duplicated"] == 1
    got = {e["guid"]: e for e in client.get("/api/v1/feed/items").json()["items"]}
    assert (got["f"]["category"], got["f"]["actionable"]) == ("产品动态", False)

    # hash 变化：分类与行动类标记一起覆盖
    changed = push(client, [item("a", title="待核条目", category="论文", content_hash="h2")]).json()
    assert changed["updated"] == 1
    after = {e["guid"]: e for e in client.get("/api/v1/feed/items").json()["items"]}["a"]
    assert (after["category"], after["actionable"], after["icon"]) == ("前沿趋势", False, "🔭")
    changed_back = push(client, [item("a", title="待核条目", category="选型确认", content_hash="h3")]).json()
    assert changed_back["updated"] == 1
    after = {e["guid"]: e for e in client.get("/api/v1/feed/items").json()["items"]}["a"]
    assert (after["category"], after["actionable"]) == ("产品动态", True)

    # RSS category 输出收敛后的分类
    xml = client.get("/feed.xml").text
    assert "<category>前沿趋势</category>" in xml
    assert "<category>产品动态</category>" in xml
    assert "<category>论文</category>" not in xml
    assert "<category>待核信息</category>" not in xml


def test_migration_converges_old_database_and_backfills_actionable(tmp_path):
    db_path = tmp_path / "feed.db"
    # 旧版整合规格的库：有扩展列，但没有 actionable，category 仍是自由文本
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
    )
    legacy = [
        ("m1", "待核信息"), ("m2", "选型决策"), ("m3", "手机散热"),
        ("m4", "友商动态"), ("m5", "论文"), ("m6", "完全未知"),
        ("m7", "压电风扇"), ("m8", "产品动态"), ("m9", None),
    ]
    for guid, category in legacy:
        conn.execute(
            "INSERT INTO feed_items (guid, title, category, published_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (guid, "旧条目 " + guid, category, STAMP, STAMP, STAMP),
        )
    conn.commit()
    conn.close()

    db = Database(db_path)
    db.init()
    db.init()  # 幂等
    with db.read() as c:
        cols = {row["name"] for row in c.execute("PRAGMA table_info(feed_items)")}
        assert "actionable" in cols
        got = {
            row["guid"]: (row["category"], row["actionable"])
            for row in c.execute("SELECT guid, category, actionable FROM feed_items")
        }
    assert got == {
        "m1": ("产品动态", 1),
        "m2": ("产品动态", 1),
        "m3": ("终端应用", 0),
        "m4": ("友商信息", 0),
        "m5": ("前沿趋势", 0),
        "m6": ("产品动态", 0),
        "m7": ("产品动态", 0),
        "m8": ("产品动态", 0),
        "m9": (None, 0),
    }

    # 已经是标准分类且带 actionable=1 的行，重复启动不得把标记清零
    with db.write() as c:
        c.execute(
            "INSERT INTO feed_items (guid, title, category, actionable, published_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("kept", "已标记条目", "产品动态", 1, STAMP, STAMP, STAMP),
        )
    db.init()
    with db.read() as c:
        row = c.execute("SELECT category, actionable FROM feed_items WHERE guid='kept'").fetchone()
        assert (row["category"], row["actionable"]) == ("产品动态", 1)
        assert c.execute("SELECT COUNT(*) FROM feed_items WHERE category = '论文'").fetchone()[0] == 0
