from __future__ import annotations

import base64
import hashlib
import time
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient

from app.main import MAX_BODY_BYTES, create_app
from conftest import ADMIN_TOKEN, INGEST_TOKEN, PNG_BYTES, fake_image_fetcher, item, make_settings, push


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def png_bytes(tag: bytes = b"x") -> bytes:
    return bytes([137, 80, 78, 71, 13, 10, 26, 10]) + tag


def ico_bytes(tag: bytes = b"x") -> bytes:
    return bytes([0, 0, 1, 0, 1, 0]) + tag


def sha1_hex(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def wait_until(fn, timeout: float = 5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.03)
    raise AssertionError("condition not met in time")


def all_items(client) -> list[dict]:
    return client.get("/api/v1/feed/items", params={"limit": 100}).json()["items"]


def get_item(client, guid: str):
    for entry in all_items(client):
        if entry["guid"] == guid:
            return entry
    return None


def auth_headers(token: str = INGEST_TOKEN) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_content_hash_change_overwrites_and_keeps_position(client):
    first = item(
        "g1",
        title="旧标题",
        kicker="旧眉题",
        category="论文",
        body_md="旧正文",
        summary="旧摘要",
        source_url="https://old.example.com/a",
        stats=[{"label": "尺寸", "value": "13"}],
        why_shown="旧理由",
        content_hash="h1",
        source_updated_at="2026-12-20T09:00:00+08:00",
        published_at="2026-12-20T08:00:00+08:00",
    )
    newer = item("g2", title="更新的条目", published_at="2026-12-22T08:00:00+08:00")
    assert push(client, [first, newer]).status_code == 200
    before = get_item(client, "g1")
    assert before["category"] == "前沿趋势" and before["actionable"] is False
    assert [entry["guid"] for entry in all_items(client)] == ["g2", "g1"]

    updated_payload = item(
        "g1",
        title="新标题",
        kicker="新眉题",
        category="选型确认",
        body_md="新正文 **粗体**",
        source_url="https://new.example.com/b",
        stats=[{"label": "静压", "value": "10 Pa"}],
        why_shown="新理由",
        content_hash="h2",
        source_updated_at="2026-12-25T21:31:00+08:00",
        published_at="2026-12-01T08:00:00+08:00",
    )
    response = push(client, [updated_payload])
    assert response.status_code == 200
    body = response.json()
    assert body["updated"] == 1 and body["created"] == 0 and body["duplicated"] == 0
    assert body["results"][0]["status"] == "updated"
    assert body["results"][0]["id"] == before["id"]

    after = get_item(client, "g1")
    assert after["title"] == "新标题"
    assert after["kicker"] == "新眉题"
    assert after["category"] == "产品动态"
    assert after["body_md"] == "新正文 **粗体**"
    assert "<strong>粗体</strong>" in after["body_html"]
    assert after["summary"] == "新正文 粗体"
    assert after["source_url"] == "https://new.example.com/b"
    assert after["stats"] == [{"label": "静压", "value": "10 Pa"}]
    assert after["why_shown"] == "新理由"
    assert after["content_hash"] == "h2"
    assert after["source_updated_at"] == "2026-12-25T13:31:00.000000+00:00"
    assert after["actionable"] is True
    assert after["published_at"] == before["published_at"]
    assert after["created_at"] == before["created_at"]
    assert [entry["guid"] for entry in all_items(client)] == ["g2", "g1"]
    assert "新标题" in client.get("/").text and "旧标题" not in client.get("/").text

    same = push(client, [updated_payload]).json()
    assert same["duplicated"] == 1 and same["updated"] == 0

    # hash 相同只补空：改标题/眉题不生效，补一个空字段才 updated
    tweak = dict(updated_payload, title="不应生效", kicker="也不应生效", source_url=None)
    assert push(client, [tweak]).json()["duplicated"] == 1
    unchanged = get_item(client, "g1")
    assert unchanged["title"] == "新标题" and unchanged["kicker"] == "新眉题"
    assert unchanged["source_url"] == "https://new.example.com/b"

    patched = dict(updated_payload, avatar_base64=b64(png_bytes(b"avatar")))
    patch_body = push(client, [patched]).json()
    assert patch_body["updated"] == 1 and patch_body["results"][0]["status"] == "updated"
    assert get_item(client, "g1")["avatar_url"] == "/media/" + sha1_hex(png_bytes(b"avatar")) + ".png"


def test_hashless_and_same_hash_only_fill_empty(client):
    push(client, [item("g1", title="原标题", why_shown="原理由", content_hash="h1", kicker=None)])
    legacy = push(client, [item("g1", title="旧格式标题", kicker="补上的眉题", why_shown="不应覆盖")]).json()
    assert legacy["updated"] == 1 and legacy["results"][0]["status"] == "updated"
    got = get_item(client, "g1")
    assert got["title"] == "原标题" and got["kicker"] == "补上的眉题" and got["why_shown"] == "原理由"

    again = push(client, [item("g1", title="旧格式标题", kicker="别的眉题", why_shown="别的理由")]).json()
    assert again["duplicated"] == 1
    assert get_item(client, "g1")["title"] == "原标题"


def test_hash_change_overwrites_and_clears_media(client, settings):
    push(client, [item("g1", title="原标题", kicker="旧眉", why_shown="旧理由", content_hash="h1", image_url="https://example.com/a.png", stats=[{"label": "a", "value": "b"}], source_url="https://example.com/a")])
    cached = wait_until(lambda: get_item(client, "g1")["image_url"])
    first_file = settings.images_dir / cached.rsplit("/", 1)[-1]
    assert first_file.is_file()

    # hash 变化但沿用同一外链：保留本地缓存，不重复下载
    same_url = push(client, [item("g1", title="新标题", content_hash="h2", image_url="https://example.com/a.png")]).json()
    assert same_url["updated"] == 1
    assert get_item(client, "g1")["image_url"] == cached
    assert first_file.is_file()

    # hash 变化且无任何媒体字段：清空旧媒体并删除文件
    cleared = push(client, [item("g1", title="清空媒体", content_hash="h3")]).json()
    assert cleared["updated"] == 1
    got = get_item(client, "g1")
    assert got["image_url"] is None
    assert got["kicker"] is None and got["why_shown"] is None
    assert got["stats"] == [] and got["source_url"] is None
    assert not first_file.exists()

    # 换成直传图片
    data = png_bytes(b"replacement")
    pushed = push(client, [item("g1", title="换图", content_hash="h4", image_base64=b64(data))]).json()
    assert pushed["updated"] == 1
    got = get_item(client, "g1")
    assert got["image_url"] == "/media/" + sha1_hex(data) + ".png"
    assert (settings.images_dir / (sha1_hex(data) + ".png")).read_bytes() == data


def test_base64_image_upload_priority_and_dry_run(tmp_path):
    calls = {"n": 0}

    def fetch(url, *, timeout=10.0, max_bytes=0):
        calls["n"] += 1
        return PNG_BYTES, "image/png"

    app = create_app(make_settings(tmp_path), image_fetcher=fetch, image_retry_base=0.01)
    with TestClient(app) as client:
        data = png_bytes(b"hello-image")
        name = sha1_hex(data) + ".png"
        r = push(client, [item("g1", title="直传", image_base64=b64(data), image_url="https://example.com/should-not-download.png")])
        assert r.status_code == 200
        body = r.json()
        assert body["created"] == 1 and "image_rejected" not in body["results"][0]
        got = get_item(client, "g1")
        assert got["image_url"] == "/media/" + name
        assert (app.state.settings.images_dir / name).read_bytes() == data
        media = client.get("/media/" + name)
        assert media.status_code == 200 and media.content == data
        assert media.headers["content-type"] == "image/png"
        assert "immutable" in media.headers["cache-control"]
        html = client.get("/").text
        assert 'src="/media/' + name + '"' in html
        assert "should-not-download" not in html
        time.sleep(0.15)
        assert calls["n"] == 0

        # dry_run 新建不落库、不落盘、不下载
        dry_data = png_bytes(b"dry-run")
        dry = push(client, [item("d1", image_base64=b64(dry_data))], dry_run=True).json()
        assert dry["created"] == 1 and dry["results"][0]["id"] is None
        assert not (app.state.settings.images_dir / (sha1_hex(dry_data) + ".png")).exists()
        assert get_item(client, "d1") is None
        # dry_run 更新只演算
        dry_upd = push(client, [item("g1", title="dry 新标题", content_hash="hx", image_base64=b64(dry_data))], dry_run=True).json()
        assert dry_upd["updated"] == 1
        assert get_item(client, "g1")["title"] == "直传"
        assert not (app.state.settings.images_dir / (sha1_hex(dry_data) + ".png")).exists()
        with app.state.db.read() as conn:
            jobs = conn.execute("SELECT COUNT(*) FROM image_jobs").fetchone()[0]
        assert jobs == 0
        assert client.get("/healthz").json()["items"] == 1


def test_invalid_base64_only_rejects_that_media_field(client, settings):
    avatar = png_bytes(b"valid-avatar")
    r = push(client, [item(
        "g2",
        title="非法配图但头像合法",
        image_base64="not-base64!!!",
        image_url="https://example.com/fallback.png",
        avatar_base64=b64(avatar),
    )])
    assert r.status_code == 200
    body = r.json()
    assert body["created"] == 1
    assert body["results"][0].get("image_rejected") is True
    assert "avatar_rejected" not in body["results"][0]
    got = get_item(client, "g2")
    assert got["title"] == "非法配图但头像合法"
    assert got["image_url"] is None
    assert got["avatar_url"] == "/media/" + sha1_hex(avatar) + ".png"
    assert (settings.images_dir / (sha1_hex(avatar) + ".png")).read_bytes() == avatar
    with client.app.state.db.read() as conn:
        row = conn.execute("SELECT image_url, image_path, avatar_url, avatar_path FROM feed_items WHERE guid='g2'").fetchone()
        jobs = conn.execute("SELECT COUNT(*) FROM image_jobs").fetchone()[0]
    assert row["image_url"] is None and row["image_path"] is None
    assert row["avatar_path"] == "images/" + sha1_hex(avatar) + ".png"
    assert jobs == 0

    # 同 hash 补上合法图片 → updated
    data = png_bytes(b"late-image")
    patched = push(client, [item("g2", image_base64=b64(data))]).json()
    assert patched["updated"] == 1 and "image_rejected" not in patched["results"][0]
    got = get_item(client, "g2")
    assert got["image_url"] == "/media/" + sha1_hex(data) + ".png"
    assert got["avatar_url"] == "/media/" + sha1_hex(avatar) + ".png"

    # 非法头像（SVG 字节 / 非 base64）只拒头像
    svg = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"
    r3 = push(client, [item("g3", image_base64=b64(png_bytes(b"ok-image")), avatar_base64=b64(svg))]).json()
    assert r3["results"][0].get("avatar_rejected") is True
    got3 = get_item(client, "g3")
    assert got3["avatar_url"] is None
    assert got3["image_url"] == "/media/" + sha1_hex(png_bytes(b"ok-image")) + ".png"

    # 补头像：ICO 仅头像允许
    ico = ico_bytes(b"favicon")
    r4 = push(client, [item("g3", avatar_base64=b64(ico))]).json()
    assert r4["updated"] == 1 and "avatar_rejected" not in r4["results"][0]
    got3 = get_item(client, "g3")
    assert got3["avatar_url"] == "/media/" + sha1_hex(ico) + ".ico"
    media = client.get(got3["avatar_url"])
    assert media.status_code == 200 and media.content == ico
    assert media.headers["content-type"] == "image/x-icon"

    # 同一 ICO 字节不允许作为配图
    r5 = push(client, [item("g4", image_base64=b64(ico))]).json()
    assert r5["results"][0].get("image_rejected") is True
    assert get_item(client, "g4")["image_url"] is None


def test_external_avatar_and_image_cached_then_deleted(tmp_path):
    calls = {"n": 0}

    def fetch(url, *, timeout=10.0, max_bytes=0):
        calls["n"] += 1
        return PNG_BYTES, "image/png"

    settings = make_settings(tmp_path, admin_token=ADMIN_TOKEN)
    app = create_app(settings, image_fetcher=fetch, image_retry_base=0.01)
    with TestClient(app) as client:
        r = push(client, [item(
            "g1",
            title="外链媒体",
            image_url="https://example.com/hero.png",
            avatar_url="https://example.com/favicon.ico",
        )])
        assert r.status_code == 200
        assert r.json()["created"] == 1
        got = wait_until(lambda: (lambda x: x if x["image_url"] and x["avatar_url"] else None)(get_item(client, "g1")))
        img_name = sha1_hex(b"https://example.com/hero.png") + ".png"
        av_name = sha1_hex(b"https://example.com/favicon.ico") + ".png"
        assert got["image_url"] == "/media/" + img_name
        assert got["avatar_url"] == "/media/" + av_name
        assert (settings.images_dir / img_name).read_bytes() == PNG_BYTES
        assert (settings.images_dir / av_name).read_bytes() == PNG_BYTES
        assert calls["n"] == 2
        html = client.get("/").text
        assert 'src="/media/' + img_name + '"' in html
        assert 'src="/media/' + av_name + '"' in html
        assert "example.com/hero.png" not in html and "example.com/favicon.ico" not in html
        with app.state.db.read() as conn:
            assert conn.execute("SELECT COUNT(*) FROM image_jobs").fetchone()[0] == 0

        # 源站失效后页面仍引用本地缓存
        resp = client.delete("/api/v1/feed/items/g1", headers=auth_headers(ADMIN_TOKEN))
        assert resp.status_code == 200
        assert not (settings.images_dir / img_name).exists()
        assert not (settings.images_dir / av_name).exists()
        assert client.get("/media/" + img_name).status_code == 404
        assert client.get("/media/" + av_name).status_code == 404


def test_batch_delete_endpoint_cleans_files_and_shared_refs(client, settings):
    shared = png_bytes(b"shared-image")
    unique = png_bytes(b"unique-image")
    ico = ico_bytes(b"c-avatar")
    assert push(client, [
        item("A", title="A", image_base64=b64(shared)),
        item("B", title="B", image_base64=b64(shared)),
        item("C", title="C", image_base64=b64(unique), avatar_base64=b64(ico)),
    ]).status_code == 200
    shared_file = settings.images_dir / (sha1_hex(shared) + ".png")
    unique_file = settings.images_dir / (sha1_hex(unique) + ".png")
    avatar_file = settings.images_dir / (sha1_hex(ico) + ".ico")
    assert shared_file.is_file() and unique_file.is_file() and avatar_file.is_file()

    url = "/api/v1/feed/items/delete"
    assert client.post(url, json={"guids": ["A"]}).status_code == 401
    assert client.post(url, json={"guids": ["A"]}, headers=auth_headers("wrong")).status_code == 401
    assert client.post(url, json={"guids": ["A"]}, headers=auth_headers(ADMIN_TOKEN)).status_code == 401
    for bad in ({"guids": "A"}, {"guids": [1]}, {"guids": [""]}, {}, {"guids": ["ok", "  "]}):
        assert client.post(url, json=bad, headers=auth_headers()).status_code == 422, bad

    r1 = client.post(url, json={"guids": ["A", "missing", "A"]}, headers=auth_headers())
    assert r1.status_code == 200 and r1.json() == {"deleted": 1, "missing": 1}
    assert get_item(client, "A") is None
    # B 仍引用共享图片，文件保留且可访问
    assert shared_file.is_file()
    b = get_item(client, "B")
    assert b["image_url"] == "/media/" + shared_file.name
    assert client.get(b["image_url"]).content == shared

    r2 = client.post(url, json={"guids": ["B", "C"]}, headers=auth_headers())
    assert r2.status_code == 200 and r2.json() == {"deleted": 2, "missing": 0}
    assert not shared_file.exists() and not unique_file.exists() and not avatar_file.exists()
    assert client.get("/media/" + shared_file.name).status_code == 404
    assert client.get("/healthz").json()["items"] == 0
    with client.app.state.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM image_jobs").fetchone()[0] == 0
    assert client.post(url, json={"guids": ["B"]}, headers=auth_headers()).json() == {"deleted": 0, "missing": 1}
    assert client.post(url, json={"guids": []}, headers=auth_headers()).json() == {"deleted": 0, "missing": 0}


def test_body_limit_validation_and_413(client, monkeypatch):
    assert MAX_BODY_BYTES == 100 * 1024 * 1024
    monkeypatch.setattr("app.main.MAX_BODY_BYTES", 64)
    big = {"items": [item("x", body_md="a" * 200)]}
    r = client.post("/api/v1/feed/items", json=big, headers=auth_headers())
    assert r.status_code == 413
    chunk = b'{"guid":"y","title":"t","published_at":"2026-12-25T08:00:00+08:00","body_md":"' + b"a" * 200 + b'"}'

    def chunks():
        yield b'{"items":['
        yield chunk
        yield b"]}"

    r2 = client.post("/api/v1/feed/items", content=chunks(), headers={**auth_headers(), "Content-Type": "application/json"})
    assert r2.status_code == 413
    assert client.get("/healthz").json()["items"] == 0

    for kwargs in (
        {"content": b"{not json", "headers": {**auth_headers(), "Content-Type": "application/json"}},
        {"json": [1, 2], "headers": auth_headers()},
        {"json": {"items": "nope"}, "headers": auth_headers()},
        {"json": {"items": [], "dry_run": "yes"}, "headers": auth_headers()},
    ):
        assert client.post("/api/v1/feed/items", **kwargs).status_code == 422


def test_read_api_exposes_upgrade_fields_and_page_renders_them(client):
    long_body = "长" * 1301
    stats = [
        {"label": "尺寸", "value": "13 mm"},
        {"label": "静压", "value": 10},
        {"label": "", "value": "空标签"},
        {"label": "缺值", "value": None},
        {"label": "布尔", "value": True},
        "junk",
    ]
    push(client, [
        item(
            "g1",
            title="行动条目",
            category="选型确认",
            body_md=long_body + " [链接](https://example.com/doc)",
            why_shown="<b>推荐理由</b>",
            stats=stats,
            source_url="https://www.example.com/post",
        ),
        item("g2", title="论文条目", category="论文", body_md="短正文"),
        item("g3", title="边界1200", category="待核", body_md="字" * 1200),
        item("g4", title="超过1200", category="行动项", body_md="字" * 1201),
    ])
    got = {entry["guid"]: entry for entry in all_items(client)}
    g1 = got["g1"]
    assert g1["stats"] == [{"label": "尺寸", "value": "13 mm"}, {"label": "静压", "value": "10"}]
    assert g1["why_shown"] == "<b>推荐理由</b>"
    assert g1["body_long"] is True
    assert g1["actionable"] is True
    assert g1["category"] == "产品动态"
    assert len(g1["summary"]) == 600 and g1["summary"].endswith("…")
    assert g1["source_domain"] == "example.com"
    assert got["g2"]["body_long"] is False and got["g2"]["actionable"] is False
    assert got["g3"]["body_long"] is False and got["g3"]["actionable"] is True
    assert got["g4"]["body_long"] is True and got["g4"]["actionable"] is True
    assert got["g2"]["category"] == "前沿趋势"
    assert got["g3"]["category"] == "产品动态" and got["g4"]["category"] == "产品动态"
    for key in ("stats", "why_shown", "content_hash", "source_updated_at", "body_long", "actionable"):
        assert key in g1

    html = client.get("/").text
    assert '<table class="stats">' in html
    assert "<th scope=\"row\">尺寸</th><td>13 mm</td>" in html
    assert "<th scope=\"row\">静压</th><td>10</td>" in html
    assert "空标签" not in html and "缺值" not in html and "布尔" not in html
    assert "为什么看到这条" in html
    assert "&lt;b&gt;推荐理由&lt;/b&gt;" in html and "<b>推荐理由</b>" not in html
    assert 'class="content is-long"' in html
    assert "立即开始" in html
    assert 'rel="noopener noreferrer"' in html


def test_rss_returns_latest_100(client):
    for batch_start in range(0, 105, 50):
        batch = [
            item(
                f"r{i:03d}",
                title=f"RSS 条目 {i}",
                kicker=f"副标题 {i}",
                published_at=f"2026-12-25T{i // 60:02d}:{i % 60:02d}:00+00:00",
            )
            for i in range(batch_start, min(batch_start + 50, 105))
        ]
        assert push(client, batch).status_code == 200
    resp = client.get("/feed.xml")
    assert resp.status_code == 200
    root = ET.fromstring(resp.content)
    entries = root.findall("./channel/item")
    assert len(entries) == 100
    guids = [e.findtext("guid") for e in entries]
    assert guids[0] == "r104" and guids[-1] == "r005"
    assert "r004" not in guids and "r000" not in guids
    assert "副标题 104" in entries[0].findtext("description")
    assert "RSS 条目 104" == entries[0].findtext("title")
