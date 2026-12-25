"""FastAPI 应用：路由、鉴权、限流与生命周期。"""

from __future__ import annotations

import base64
import hmac
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import __version__
from .backup import BackupScheduler
from .config import Settings
from .db import Database
from .feed import (
    CursorError,
    DEFAULT_LIMIT,
    MAX_LIMIT,
    RSS_LIMIT,
    build_rss,
    list_categories,
    query_items,
)
from .images import (
    RETRY_BASE_SECONDS,
    ImageWorker,
    fetch_image,
    is_valid_media_filename,
    mime_for_filename,
    remove_image_if_unreferenced,
)
from .ingest import MAX_BATCH, IngestValidationError, ingest
from .ratelimit import RateLimiter

log = logging.getLogger("muse_feed")

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

INGEST_RATE_LIMIT = 60
INGEST_RATE_WINDOW = 60.0
MAX_BODY_BYTES = 100 * 1024 * 1024  # 100MB，含 base64 直传图片
MEDIA_CACHE_SECONDS = 365 * 24 * 3600

_CSP_PAGE = (
    "default-src 'self'; img-src 'self' data: https: http:; script-src 'self'; style-src 'self'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def _bearer_token(request: Request) -> str | None:
    raw = request.headers.get("authorization")
    if not raw:
        return None
    parts = raw.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _token_matches(provided: str | None, expected: str) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _basic_matches(request: Request, expected: str) -> bool:
    raw = request.headers.get("authorization")
    if not raw:
        return False
    parts = raw.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return False
    try:
        decoded = base64.b64decode(parts[1].strip(), validate=True).decode("utf-8")
    except Exception:
        return False
    if ":" not in decoded:
        return False
    username, _, password = decoded.partition(":")
    return _token_matches(password, expected) or _token_matches(username, expected)


async def _read_json_body(request: Request):
    """按 100MB 上限流式读取请求体并解析 JSON；不把原始 body 写入日志。"""
    declared = request.headers.get("content-length")
    if declared:
        try:
            if int(declared) > MAX_BODY_BYTES:
                raise HTTPException(status_code=413, detail="请求体超过 100MB 上限")
        except ValueError:
            pass
    chunks: list[bytes] = []
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_BODY_BYTES:
                raise HTTPException(status_code=413, detail="请求体超过 100MB 上限")
            chunks.append(chunk)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=422, detail="无法读取请求体")
    try:
        return json.loads(b"".join(chunks))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=422, detail="请求体不是合法 JSON")


def create_app(
    settings: Settings,
    *,
    image_fetcher: Callable[..., tuple[bytes, str]] = fetch_image,
    image_retry_base: float = RETRY_BASE_SECONDS,
    limiter: RateLimiter | None = None,
) -> FastAPI:
    db = Database(settings.db_path)
    worker = ImageWorker(db, settings.images_dir, retry_base=image_retry_base, fetch=image_fetcher)
    scheduler = BackupScheduler(settings.db_path, settings.backup_dir)
    rate_limiter = limiter or RateLimiter(limit=INGEST_RATE_LIMIT, window=INGEST_RATE_WINDOW)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        settings.images_dir.mkdir(parents=True, exist_ok=True)
        settings.backup_dir.mkdir(parents=True, exist_ok=True)
        db.init()
        worker.start()
        scheduler.start()
        try:
            yield
        finally:
            scheduler.stop()
            worker.stop()

    app = FastAPI(
        title="Muse 动态推送服务",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.db = db
    app.state.worker = worker
    app.state.backup_scheduler = scheduler
    app.state.rate_limiter = rate_limiter

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers.setdefault("Content-Security-Policy", _CSP_PAGE)
        return response

    # ── 鉴权 ────────────────────────────────────────────────────────────────
    def require_ingest(request: Request) -> None:
        if not _token_matches(_bearer_token(request), settings.ingest_token):
            raise HTTPException(
                status_code=401,
                detail="无效或缺失的推送令牌",
                headers={"WWW-Authenticate": "Bearer"},
            )

    def require_read(request: Request) -> None:
        if settings.public:
            return
        expected = settings.admin_token
        if _token_matches(_bearer_token(request), expected) or _basic_matches(request, expected):
            return
        raise HTTPException(
            status_code=401,
            detail="需要管理员令牌访问",
            headers={"WWW-Authenticate": 'Basic realm="muse-feed", charset="UTF-8"'},
        )

    def require_admin(request: Request) -> None:
        if not settings.admin_token:
            raise HTTPException(status_code=404, detail="未启用管理接口")
        if not _token_matches(_bearer_token(request), settings.admin_token):
            raise HTTPException(
                status_code=401,
                detail="无效或缺失的管理令牌",
                headers={"WWW-Authenticate": "Bearer"},
            )

    # ── 推送 ────────────────────────────────────────────────────────────────
    @app.post("/api/v1/feed/items")
    async def push_items(request: Request):
        client_ip = request.client.host if request.client else "unknown"
        allowed, retry_after = rate_limiter.allow(client_ip)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="请求过于频繁，请稍后重试",
                headers={"Retry-After": str(retry_after)},
            )
        require_ingest(request)
        payload = await _read_json_body(request)
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象")
        dry_run = payload.get("dry_run", False)
        if not isinstance(dry_run, bool):
            raise HTTPException(status_code=422, detail="dry_run 必须是布尔值")
        raw_items = payload.get("items")
        if not isinstance(raw_items, list):
            raise HTTPException(status_code=422, detail="items 必须是数组")
        if len(raw_items) > MAX_BATCH:
            raise HTTPException(status_code=422, detail=f"单批最多 {MAX_BATCH} 条，当前 {len(raw_items)} 条")
        try:
            receipt, media_jobs = ingest(db, raw_items, dry_run=dry_run, images_dir=settings.images_dir)
        except IngestValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        if not dry_run:
            for guid, kind, media_url in media_jobs:
                worker.enqueue(guid, media_url, kind=kind)
        return receipt

    @app.post("/api/v1/feed/items/delete")
    async def delete_items(request: Request):
        """Muse 侧删除同步：按 guid 批量删除并清理本地图片/头像缓存。"""
        client_ip = request.client.host if request.client else "unknown"
        allowed, retry_after = rate_limiter.allow(client_ip)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="请求过于频繁，请稍后重试",
                headers={"Retry-After": str(retry_after)},
            )
        require_ingest(request)
        payload = await _read_json_body(request)
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象")
        raw_guids = payload.get("guids")
        if not isinstance(raw_guids, list):
            raise HTTPException(status_code=422, detail="guids 必须是数组")
        guids: list[str] = []
        seen: set[str] = set()
        for index, guid in enumerate(raw_guids):
            if not isinstance(guid, str) or not guid.strip():
                raise HTTPException(status_code=422, detail=f"guids[{index}] 必须是非空字符串")
            if guid not in seen:
                seen.add(guid)
                guids.append(guid)
        deleted = 0
        missing = 0
        orphan_paths: list[str | None] = []
        with db.write() as conn:
            for guid in guids:
                row = conn.execute(
                    "SELECT id, image_path, avatar_path FROM feed_items WHERE guid = ?", (guid,)
                ).fetchone()
                if row is None:
                    missing += 1
                    continue
                conn.execute("DELETE FROM feed_items WHERE id = ?", (row["id"],))
                deleted += 1
                orphan_paths.extend([row["image_path"], row["avatar_path"]])
        for path in orphan_paths:
            remove_image_if_unreferenced(db, settings.images_dir, path)
        return {"deleted": deleted, "missing": missing}

    # ── 读取 ────────────────────────────────────────────────────────────────
    @app.get("/api/v1/feed/items")
    def get_items(
        request: Request,
        cursor: str | None = Query(default=None),
        limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
        category: str | None = Query(default=None),
        q: str | None = Query(default=None),
    ):
        require_read(request)
        try:
            items, next_cursor = query_items(
                db, limit=limit, cursor=cursor or None, category=category, q=q
            )
        except CursorError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        return {"items": items, "next_cursor": next_cursor}

    @app.get("/", response_class=HTMLResponse)
    def index(
        request: Request,
        category: str | None = Query(default=None),
        q: str | None = Query(default=None),
    ):
        require_read(request)
        category = (category or "").strip()
        q = (q or "").strip()
        items, next_cursor = query_items(db, limit=DEFAULT_LIMIT, category=category, q=q)
        categories = list_categories(db)
        if category and category not in categories:
            categories.append(category)
        config = {
            "api": "/api/v1/feed/items",
            "cursor": next_cursor,
            "category": category,
            "q": q,
            "limit": DEFAULT_LIMIT,
            "show_meta": settings.show_meta,
            "discuss_mode": settings.discuss_mode,
            "column_width": settings.column_width,
        }
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "title": settings.title,
                "items": items,
                "categories": categories,
                "active_category": category,
                "q": q,
                "next_cursor": next_cursor,
                "config": config,
                "show_meta": settings.show_meta,
                "discuss_mode": settings.discuss_mode,
                "column_width": settings.column_width,
                "limit": DEFAULT_LIMIT,
            },
        )

    @app.get("/theme.css")
    def theme_css():
        # CSP style-src 'self' 下不能内联 style，列宽由这个极小样式表下发。
        css = f":root {{ --column-width: {int(settings.column_width)}px; }}\n"
        return Response(
            content=css,
            media_type="text/css; charset=utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/feed.xml")
    def feed_xml(request: Request):
        require_read(request)
        items, _ = query_items(db, limit=RSS_LIMIT)
        base_url = str(request.base_url).rstrip("/")
        xml_bytes = build_rss(
            items, title=settings.title, base_url=base_url, images_dir=settings.images_dir
        )
        return Response(content=xml_bytes, media_type="application/rss+xml; charset=utf-8")

    @app.get("/media/{filename}")
    def media(request: Request, filename: str):
        require_read(request)
        if not is_valid_media_filename(filename):
            raise HTTPException(status_code=404, detail="文件不存在")
        images_root = settings.images_dir.resolve()
        path = (images_root / filename).resolve()
        if path.parent != images_root or not path.is_file():
            raise HTTPException(status_code=404, detail="文件不存在")
        # 文件名是内容哈希（直传）或 URL 哈希（外链缓存），不会原地变更，可长缓存。
        visibility = "public" if settings.public else "private"
        cache_control = f"{visibility}, max-age={MEDIA_CACHE_SECONDS}, immutable"
        return FileResponse(
            path,
            media_type=mime_for_filename(filename),
            headers={
                "Cache-Control": cache_control,
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )

    @app.get("/healthz")
    def healthz():
        with db.read() as conn:
            total = conn.execute("SELECT COUNT(*) FROM feed_items").fetchone()[0]
        return {"ok": True, "items": int(total)}

    # ── 管理 ────────────────────────────────────────────────────────────────
    @app.delete("/api/v1/feed/items/{guid:path}")
    def delete_item(request: Request, guid: str):
        require_admin(request)
        with db.write() as conn:
            row = conn.execute(
                "SELECT id, image_path, avatar_path FROM feed_items WHERE guid = ?", (guid,)
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="条目不存在")
            item_id = row["id"]
            image_path = row["image_path"]
            avatar_path = row["avatar_path"]
            conn.execute("DELETE FROM feed_items WHERE id = ?", (item_id,))
        remove_image_if_unreferenced(db, settings.images_dir, image_path)
        remove_image_if_unreferenced(db, settings.images_dir, avatar_path)
        return {"ok": True, "guid": guid, "id": item_id}

    return app
