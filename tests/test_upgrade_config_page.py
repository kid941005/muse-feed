from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app.config import ConfigError, load_settings
from app.main import create_app
from conftest import ADMIN_TOKEN, fake_image_fetcher, item, make_settings, push


def test_load_settings_upgrade_defaults_and_overrides(tmp_path):
    base = {"FEED_INGEST_TOKEN": "tok", "FEED_DATA_DIR": str(tmp_path)}
    s = load_settings(base)
    assert s.column_width == 960 and s.show_meta is False and s.discuss_mode == "why" and s.title == "动态"

    s2 = load_settings({
        **base,
        "FEED_COLUMN_WIDTH": "1200",
        "FEED_SHOW_META": "true",
        "FEED_DISCUSS_MODE": "SOURCE",
        "FEED_TITLE": "   ",
    })
    assert s2.column_width == 1200 and s2.show_meta is True and s2.discuss_mode == "source"
    assert s2.title == "动态"

    s3 = load_settings({**base, "FEED_COLUMN_WIDTH": "1", "FEED_SHOW_META": "0", "FEED_DISCUSS_MODE": "why", "FEED_TITLE": "压电动态"})
    assert s3.column_width == 1 and s3.show_meta is False and s3.title == "压电动态"
    assert load_settings({**base, "FEED_COLUMN_WIDTH": "10000"}).column_width == 10000


@pytest.mark.parametrize(
    "key,value",
    [
        ("FEED_COLUMN_WIDTH", "0"),
        ("FEED_COLUMN_WIDTH", "10001"),
        ("FEED_COLUMN_WIDTH", "abc"),
        ("FEED_COLUMN_WIDTH", "960.5"),
        ("FEED_SHOW_META", "maybe"),
        ("FEED_DISCUSS_MODE", "chat"),
    ],
)
def test_load_settings_rejects_bad_upgrade_values(tmp_path, key, value):
    env = {"FEED_INGEST_TOKEN": "tok", "FEED_DATA_DIR": str(tmp_path), key: value}
    with pytest.raises(ConfigError):
        load_settings(env)


def test_default_page_layout_config_and_theme(client):
    push(client, [
        item("a", title="论文一", category="论文", source_url="https://www.example.com/a", why_shown="推荐理由"),
        item("b", title="论文二", category="论文"),
        item("c", title="散热一", category="手机散热", source_url="https://example.org/c"),
    ])
    r = client.get("/")
    assert r.status_code == 200
    html = r.text
    assert '<h1 class="site-title">测试动态</h1>' in html
    assert '<link rel="stylesheet" href="/theme.css">' in html
    assert not re.search(r"\sstyle\s*=", html, re.I)
    assert "style-src 'self'" in r.headers["content-security-policy"]
    assert "'unsafe-inline'" not in r.headers["content-security-policy"]

    # 筛选面板常驻显示：没有折叠按钮，也不带 hidden 属性
    assert 'id="filter-toggle"' not in html
    assert 'class="filter-panel" id="filter-panel" aria-label="筛选">' in html
    assert 'class="filter-panel" id="filter-panel" aria-label="筛选" hidden' not in html
    assert 'id="search-form"' in html and 'id="search-input"' in html
    # 分类 chips：固定全部 + 四类，按用户指定顺序，与条数无关
    assert re.findall(r'class="chip[^"]*"[^>]*data-category="([^"]*)"', html) == [
        "", "友商信息", "产品动态", "终端应用", "前沿趋势",
    ]

    # feed 数据属性
    assert 'data-limit="30"' in html
    assert 'data-show-meta="false"' in html
    assert 'data-discuss-mode="why"' in html

    # 默认隐藏 meta 行
    assert 'class="meta"' not in html and "meta-cat" not in html
    # 默认 why 模式：讨论为按钮，why 面板存在；不是外链
    assert 'class="action discuss" aria-expanded="false" aria-controls="why-' in html
    assert 'class="action discuss" href=' not in html
    assert "为什么看到这条" in html and "推荐理由" in html and "暂无推荐理由" in html
    # 非行动类不显示“立即开始”
    assert "立即开始" not in html

    css = client.get("/theme.css")
    assert css.status_code == 200
    assert "text/css" in css.headers["content-type"]
    assert css.headers["cache-control"] == "no-cache"
    assert css.text.strip() == ":root { --column-width: 960px; }"


def test_show_meta_and_source_discuss_mode(tmp_path):
    settings = make_settings(tmp_path, column_width=1120, show_meta=True, discuss_mode="source")
    app = create_app(settings, image_fetcher=fake_image_fetcher)
    with TestClient(app) as c:
        push(c, [
            item("a", title="带原文", category="论文", source_url="https://www.example.com/a", why_shown="隐藏的理由"),
            item("b", title="无原文", category="手机散热"),
        ])
        html = c.get("/").text
        assert 'data-show-meta="true"' in html
        assert 'data-discuss-mode="source"' in html
        assert 'class="meta"' in html
        assert '<span class="meta-cat">前沿趋势</span>' in html
        assert '<span class="meta-domain">example.com</span>' in html
        assert '<span class="meta-cat">终端应用</span>' in html
        # source 模式：讨论直接跳原文，不渲染 why 面板
        assert '<a class="action discuss" href="https://www.example.com/a" target="_blank" rel="noopener noreferrer">' in html
        assert '<button type="button" class="action discuss" disabled>' in html
        assert "为什么看到这条" not in html and "隐藏的理由" not in html
        assert "why-panel" not in html
        assert c.get("/theme.css").text.strip() == ":root { --column-width: 1120px; }"
        assert 'data-discuss-mode="source"' in html


def test_custom_title_and_actionable_card(client):
    push(client, [
        item("a", title="待办条目", category="待核", source_url="https://example.com/start"),
        item("b", title="无链接待办", category="选型"),
        item("c", title="普通条目", category="论文", source_url="https://example.com/x"),
    ])
    html = client.get("/").text
    assert '<h1 class="site-title">测试动态</h1>' in html
    # 有原文的行动卡是外链，无原文是禁用按钮
    assert '<a class="action start" href="https://example.com/start" target="_blank" rel="noopener noreferrer">' in html
    assert '<button type="button" class="action start" disabled>' in html
    assert html.count("立即开始") == 2


def test_private_mode_media_and_theme(tmp_path):
    settings = make_settings(tmp_path, public=False, admin_token=ADMIN_TOKEN)
    app = create_app(settings, image_fetcher=fake_image_fetcher)
    with TestClient(app) as c:
        push(c, [item("a", title="私有", image_url="https://example.com/pic.png")])
        assert c.get("/").status_code == 401
        assert c.get("/theme.css").status_code == 200
        auth = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
        assert c.get("/", headers=auth).status_code == 200
        assert c.get("/api/v1/feed/items", headers=auth).status_code == 200
        assert c.get("/feed.xml", headers=auth).status_code == 200
        media = c.get("/media/anything.png")
        assert media.status_code == 401
        # 缓存完成后媒体需鉴权且为 private 缓存
        import time
        deadline = time.time() + 5
        url = None
        while time.time() < deadline:
            items = c.get("/api/v1/feed/items", headers=auth).json()["items"]
            if items and items[0]["image_url"]:
                url = items[0]["image_url"]
                break
            time.sleep(0.03)
        assert url
        assert c.get(url).status_code == 401
        ok = c.get(url, headers=auth)
        assert ok.status_code == 200
        assert ok.headers["cache-control"].startswith("private, max-age=31536000, immutable")
        assert "sandbox" in ok.headers["content-security-policy"]
