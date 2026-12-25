"""文本处理：时间、URL、Markdown 渲染与清洗、摘要派生、展示辅助。"""

from __future__ import annotations

import html as html_lib
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import markdown as md_lib
import nh3
from markdown.extensions import Extension
from markdown.treeprocessors import Treeprocessor

# ── 时间 ────────────────────────────────────────────────────────────────────

_UTC_FMT = "%Y-%m-%dT%H:%M:%S.%f+00:00"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_utc(dt: datetime) -> str:
    """固定宽度 UTC ISO 8601（带 +00:00），保证字符串排序与时间排序一致。"""
    return dt.astimezone(timezone.utc).strftime(_UTC_FMT)


def now_iso() -> str:
    return format_utc(utc_now())


def parse_published_at(raw: object) -> datetime:
    """解析带时区的 ISO 8601；不带时区、非字符串或格式错误一律抛 ValueError。"""
    if not isinstance(raw, str):
        raise ValueError("published_at 必须是 ISO 8601 字符串")
    text = raw.strip()
    if not text:
        raise ValueError("published_at 不能为空")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("published_at 不是合法的 ISO 8601 时间") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("published_at 必须带时区，例如 2026-12-25T08:00:00+08:00")
    return dt.astimezone(timezone.utc)


def parse_stored_utc(text: str) -> datetime:
    return datetime.strptime(text, _UTC_FMT).replace(tzinfo=timezone.utc)


def relative_time(dt: datetime, now: datetime | None = None) -> str:
    now = now or utc_now()
    diff = (now - dt).total_seconds()
    if diff < 60:
        return "刚刚"
    if diff < 3600:
        return f"{int(diff // 60)}分钟前"
    local = dt.astimezone()
    local_now = now.astimezone()
    if local.date() == local_now.date():
        return f"{int(diff // 3600)}小时前"
    if local.date() == (local_now - timedelta(days=1)).date():
        return "昨天 " + local.strftime("%H:%M")
    if local.year == local_now.year:
        return f"{local.month}月{local.day}日"
    return f"{local.year}年{local.month}月{local.day}日"


def full_time(dt: datetime) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


# ── URL 与文本清洗 ──────────────────────────────────────────────────────────

_URL_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")


def clean_http_url(raw: object) -> str | None:
    """推送字段用：只接受 http/https 绝对地址，非法返回 None。"""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or _URL_WS_RE.search(text):
        return None
    try:
        parts = urlsplit(text)
        _ = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if not parts.netloc or not parts.hostname:
        return None
    return text


def truncate(text: str, limit: int) -> str:
    return text[:limit]


def source_domain(url: str | None) -> str | None:
    if not url:
        return None
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower()
    if host.startswith("www."):
        host = host[4:]
    return host or None


# ── Markdown → 清洗后的 HTML ────────────────────────────────────────────────


class _BlankLinkTreeprocessor(Treeprocessor):
    def run(self, root):
        for anchor in root.iter("a"):
            anchor.set("target", "_blank")
        return root


class _BlankLinkExtension(Extension):
    def extendMarkdown(self, md):
        md.treeprocessors.register(_BlankLinkTreeprocessor(md), "feed_blank_links", 1)


_ALLOWED_TAGS = {
    "p", "br", "strong", "b", "em", "i", "u", "s", "del", "ins", "mark", "small",
    "sub", "sup", "code", "pre", "blockquote", "ul", "ol", "li", "a", "img", "hr",
    "h1", "h2", "h3", "h4", "h5", "h6", "table", "thead", "tbody", "tr", "th", "td",
    "span", "div",
}

_ALLOWED_ATTRS = {
    "a": {"href", "title", "target"},
    "img": {"src", "alt", "title", "width", "height"},
    "ol": {"start"},
    "th": {"align", "colspan", "rowspan"},
    "td": {"align", "colspan", "rowspan"},
    "code": {"class"},
}

_MD_EXTENSIONS = ["extra", "sane_lists", "nl2br", _BlankLinkExtension()]


def markdown_to_html(text: str | None) -> str:
    """渲染 Markdown 并按白名单清洗 HTML；链接新窗口打开并带 noopener noreferrer。"""
    if not text or not text.strip():
        return ""
    raw_html = md_lib.markdown(text, extensions=_MD_EXTENSIONS, output_format="html")
    return nh3.clean(
        raw_html,
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRS,
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer",
        strip_comments=True,
    )


# ── Markdown → 纯文本摘要 ───────────────────────────────────────────────────

_FENCE_RE = re.compile(r"```.*?```", re.S)
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_AUTOLINK_RE = re.compile(r"<((?:https?://)[^>\s]+)>")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_LINE_MARK_RE = re.compile(r"^[ \t]{0,3}(?:#{1,6}[ \t]+|>[ \t]?|[-*+][ \t]+|\d+[.)][ \t]+)", re.M)
_EMPHASIS_RE = re.compile(r"(\*\*|__|\*|_|~~|`)")
_SPACE_RE = re.compile(r"\s+")
SUMMARY_LIMIT = 600


def markdown_to_text(text: str | None) -> str:
    if not text:
        return ""
    out = _FENCE_RE.sub(lambda m: m.group(0).strip("`"), text)
    out = _MD_IMAGE_RE.sub(lambda m: m.group(1), out)
    out = _MD_LINK_RE.sub(lambda m: m.group(1), out)
    out = _AUTOLINK_RE.sub(lambda m: m.group(1), out)
    out = _HTML_TAG_RE.sub(" ", out)
    out = _LINE_MARK_RE.sub("", out)
    out = _EMPHASIS_RE.sub("", out)
    out = out.replace("\\", "")
    out = html_lib.unescape(out)
    return _SPACE_RE.sub(" ", out).strip()


def derive_summary(body_md: str | None) -> str | None:
    text = markdown_to_text(body_md)
    if not text:
        return None
    if len(text) > SUMMARY_LIMIT:
        # 连同省略号在内不超过 SUMMARY_LIMIT 个字符。
        return text[: SUMMARY_LIMIT - 1].rstrip() + "…"
    return text


# ── 行动类分类（前端“立即开始”按钮）─────────────────────────────────────────

ACTIONABLE_KEYWORDS: tuple[str, ...] = ("确认", "待核", "选型", "决策", "行动", "待办")


def is_actionable_category(category: str | None) -> bool:
    if not category:
        return False
    return any(keyword in category for keyword in ACTIONABLE_KEYWORDS)


# ── 分类标签（固定四类）──────────────────────────────────────────────────────

CANONICAL_CATEGORIES: tuple[str, ...] = ("友商信息", "产品动态", "终端应用", "前沿趋势")
DEFAULT_CATEGORY = "产品动态"

# 旧自由文本分类精确映射到四类；未列出的按关键词兜底。
CATEGORY_ALIASES: dict[str, str] = {
    "友商动态": "友商信息",
    "友商观察": "友商信息",
    "友商": "友商信息",
    "竞品动态": "友商信息",
    "竞品": "友商信息",
    "竞争对手": "友商信息",
    "压电风扇": "产品动态",
    "压电微泵": "产品动态",
    "压电液泵": "产品动态",
    "压电气泵": "产品动态",
    "驱动芯片": "产品动态",
    "选型决策": "产品动态",
    "待核信息": "产品动态",
    "手机散热": "终端应用",
    "客户端": "终端应用",
    "论文": "前沿趋势",
    "压电专利": "前沿趋势",
    "专利": "前沿趋势",
}

# 关键词按顺序匹配：友商信息 → 终端应用 → 前沿趋势 → 产品动态。
_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("友商信息", ("友商", "竞品", "竞争对手", "同行", "对手")),
    ("终端应用", ("终端", "应用", "手机", "客户端", "可穿戴", "车载", "汽车", "医疗", "家居", "消费电子", "散热")),
    ("前沿趋势", ("前沿", "趋势", "论文", "研究", "学术", "专利", "标准", "综述", "洞察", "报告")),
    ("产品动态", ("产品", "风扇", "微泵", "液泵", "气泵", "芯片", "驱动", "器件", "模组", "新品", "发布", "选型", "待核", "确认", "决策", "行动", "待办")),
)


def normalize_category(category: str | None) -> str | None:
    """把任意分类文本收敛为固定四类之一；空值返回 None，未知值归入产品动态。"""
    if not isinstance(category, str):
        return None
    raw = category.strip()
    if not raw:
        return None
    if raw in CANONICAL_CATEGORIES:
        return raw
    if raw in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[raw]
    for canonical, keywords in _CATEGORY_RULES:
        if any(keyword in raw for keyword in keywords):
            return canonical
    return DEFAULT_CATEGORY


# ── 分类头像 ────────────────────────────────────────────────────────────────

CATEGORY_ICONS: dict[str, str] = {
    "友商信息": "🏭",
    "产品动态": "🚀",
    "终端应用": "📱",
    "前沿趋势": "🔭",
}


def category_icon(category: str | None) -> str | None:
    canonical = normalize_category(category)
    if canonical is None:
        return None
    return CATEGORY_ICONS.get(canonical)


def initial_char(category: str | None, title: str | None) -> str:
    for value in (category, title):
        if value:
            stripped = value.strip()
            if stripped:
                return stripped[0].upper()
    return "·"
