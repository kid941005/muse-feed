from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.textutil import (
    CANONICAL_CATEGORIES,
    category_icon,
    clean_http_url,
    derive_summary,
    format_utc,
    initial_char,
    markdown_to_html,
    normalize_category,
    parse_published_at,
    relative_time,
    source_domain,
)


def test_parse_published_at_normalizes_to_utc():
    dt = parse_published_at('2026-12-25T08:00:00+08:00')
    assert format_utc(dt) == '2026-12-25T00:00:00.000000+00:00'


@pytest.mark.parametrize('raw', ['2026-12-25T08:00:00', '', 'not-a-date', 123, None])
def test_parse_published_at_rejects_naive_or_invalid(raw):
    with pytest.raises(ValueError):
        parse_published_at(raw)


def test_clean_http_url():
    assert clean_http_url(' https://example.com/a?b=1 ') == 'https://example.com/a?b=1'
    for bad in ['javascript:alert(1)', 'ftp://example.com/a', '//example.com', 'https://exa mple.com', None, 5]:
        assert clean_http_url(bad) is None


def test_source_domain_strips_www():
    assert source_domain('https://www.example.com/x') == 'example.com'
    assert source_domain(None) is None


def test_markdown_to_html_sanitizes_and_links_new_tab():
    html = markdown_to_html('**粗体** <script>alert(1)</script> [链接](https://example.com)')
    assert '<strong>粗体</strong>' in html
    assert '<script' not in html
    assert 'target="_blank"' in html
    assert 'noopener noreferrer' in html


def test_markdown_to_html_empty():
    assert markdown_to_html(None) == ''
    assert markdown_to_html('   ') == ''


def test_derive_summary_strips_markdown_and_truncates():
    assert derive_summary('# 标题\n\n- 第一项 **重点** [链接](https://x.test)') == '标题 第一项 重点 链接'
    assert derive_summary('字' * 400) == '字' * 400
    out = derive_summary('字' * 700)
    assert len(out) == 600 and out.endswith('…')
    assert derive_summary('   ') is None


def test_category_icons_and_initial():
    assert CANONICAL_CATEGORIES == ('友商信息', '产品动态', '终端应用', '前沿趋势')
    assert category_icon('友商信息') == '🏭'
    assert category_icon('产品动态') == '🚀'
    assert category_icon('终端应用') == '📱'
    assert category_icon('前沿趋势') == '🔭'
    # 旧分类名经规范化后仍取到新图标
    assert category_icon('论文') == '🔭'
    assert category_icon('压电风扇') == '🚀'
    assert category_icon(None) is None
    assert category_icon('   ') is None
    assert initial_char('未知分类', '标题') == '未'
    assert initial_char(None, 'hello') == 'H'
    assert initial_char(None, None) == '·'


def test_normalize_category_maps_legacy_values_to_four_tags():
    # 四类标准值原样保留（忽略首尾空白）
    for name in CANONICAL_CATEGORIES:
        assert normalize_category(name) == name
        assert normalize_category('  ' + name + '  ') == name
    # 旧分类精确映射
    expected = {
        '友商动态': '友商信息', '友商观察': '友商信息', '竞品动态': '友商信息',
        '压电风扇': '产品动态', '压电微泵': '产品动态', '压电液泵': '产品动态', '压电气泵': '产品动态',
        '驱动芯片': '产品动态', '待核信息': '产品动态', '选型决策': '产品动态',
        '手机散热': '终端应用', '客户端': '终端应用',
        '论文': '前沿趋势', '压电专利': '前沿趋势', '专利': '前沿趋势',
    }
    for raw, canonical in expected.items():
        assert normalize_category(raw) == canonical, raw
    # 关键词兜底
    assert normalize_category('友商新品发布') == '友商信息'
    assert normalize_category('手机散热方案') == '终端应用'
    assert normalize_category('行业趋势洞察') == '前沿趋势'
    assert normalize_category('压电微泵新品') == '产品动态'
    # 未知与空值
    assert normalize_category('完全未知的标签') == '产品动态'
    assert normalize_category('') is None
    assert normalize_category('   ') is None
    assert normalize_category(None) is None


def test_relative_time():
    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    assert relative_time(now - timedelta(seconds=30), now) == '刚刚'
    assert relative_time(now - timedelta(minutes=5), now) == '5分钟前'
