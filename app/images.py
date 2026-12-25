"""配图/头像异步下载缓存、base64 上传落盘：SSRF 防护、大小/类型限制、指数退避重试。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import logging
import os
import re
import socket
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlsplit

import httpx

from .db import Database
from .textutil import now_iso as utc_now_iso

log = logging.getLogger("muse_feed.images")

MAX_BYTES = 10 * 1024 * 1024
TIMEOUT_SECONDS = 10.0
MAX_ATTEMPTS = 5
RETRY_BASE_SECONDS = 5.0
MAX_REDIRECTS = 5
_CHUNK = 64 * 1024
_FILENAME_RE = re.compile(r"^[0-9a-f]{40}\.[a-z0-9]{1,8}$")

_EXT_BY_TYPE = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/pjpeg": "jpg",
    "image/png": "png",
    "image/apng": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/avif": "avif",
    "image/svg+xml": "svg",
    "image/bmp": "bmp",
    "image/x-icon": "ico",
    "image/vnd.microsoft.icon": "ico",
    "image/tiff": "tif",
}

_MIME_BY_EXT = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "avif": "image/avif",
    "svg": "image/svg+xml",
    "bmp": "image/bmp",
    "ico": "image/x-icon",
    "tif": "image/tiff",
    "tiff": "image/tiff",
}


class ImageError(Exception):
    """图片下载失败；异常消息只含短原因码，不含 URL。"""


class UnsafeURLError(ImageError):
    """目标地址不允许访问（协议、内网/回环地址、重定向到内网等）。"""


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address | str) -> bool:
    if isinstance(ip, str):
        try:
            ip = ipaddress.ip_address(ip.split("%")[0])
        except ValueError:
            return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def check_url_target(url: str) -> tuple[str, str, int]:
    """校验协议并解析主机；任一解析结果不是公网地址即拒绝。返回 (scheme, host, port)。"""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsafeURLError("bad-url") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise UnsafeURLError("scheme")
    host = parts.hostname
    if not host:
        raise UnsafeURLError("host")
    port = port or (443 if scheme == "https" else 80)
    try:
        literal = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        literal = None
    if literal is not None:
        if not is_public_ip(literal):
            raise UnsafeURLError("non-public-address")
        return scheme, host, port
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ImageError("dns") from exc
    if not infos:
        raise ImageError("dns")
    for info in infos:
        try:
            addr = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        except ValueError as exc:
            raise UnsafeURLError("address") from exc
        if not is_public_ip(addr):
            raise UnsafeURLError("non-public-address")
    return scheme, host, port


def _verify_peer(response: httpx.Response) -> None:
    """连接建立后复核实际对端 IP，堵住 DNS 重绑定空窗。"""
    try:
        stream = response.extensions.get("network_stream")
        if stream is None:
            return
        peer = stream.get_extra_info("peername")
        if not peer:
            return
        addr = str(peer[0]).split("%")[0]
        if not is_public_ip(addr):
            raise UnsafeURLError("non-public-peer")
    except UnsafeURLError:
        raise
    except Exception:  # pragma: no cover - 传输层不提供 peername 时跳过
        return


def fetch_image(
    url: str,
    *,
    timeout: float = TIMEOUT_SECONDS,
    max_bytes: int = MAX_BYTES,
    transport: httpx.BaseTransport | None = None,
) -> tuple[bytes, str]:
    """下载图片并返回 (bytes, content_type)。逐跳校验重定向目标，限制超时、大小与类型。"""
    deadline = time.monotonic() + timeout
    current = url
    client_kwargs: dict = {
        "trust_env": False,
        "follow_redirects": False,
        "timeout": httpx.Timeout(timeout),
    }
    if transport is not None:
        client_kwargs["transport"] = transport
    with httpx.Client(**client_kwargs) as client:
        for _ in range(MAX_REDIRECTS + 1):
            check_url_target(current)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ImageError("timeout")
            try:
                with client.stream(
                    "GET",
                    current,
                    headers={"User-Agent": "muse-feed/1.0 (image-cache)", "Accept": "image/*"},
                    timeout=httpx.Timeout(remaining),
                ) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            raise ImageError("redirect")
                        current = urljoin(current, location)
                        continue
                    if response.status_code != 200:
                        raise ImageError(f"http-{response.status_code}")
                    _verify_peer(response)
                    content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
                    if not content_type.startswith("image/") or len(content_type) <= len("image/"):
                        raise ImageError("content-type")
                    declared = (response.headers.get("content-length") or "").strip()
                    if declared.isdigit() and int(declared) > max_bytes:
                        raise ImageError("too-large")
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in response.iter_bytes(_CHUNK):
                        total += len(chunk)
                        if total > max_bytes:
                            raise ImageError("too-large")
                        if time.monotonic() > deadline:
                            raise ImageError("timeout")
                        chunks.append(chunk)
                    data = b"".join(chunks)
                    if not data:
                        raise ImageError("empty")
                    return data, content_type
            except httpx.TimeoutException as exc:
                raise ImageError("timeout") from exc
            except httpx.HTTPError as exc:
                raise ImageError("network") from exc
    raise ImageError("too-many-redirects")


def extension_for(content_type: str) -> str:
    ctype = content_type.strip().lower()
    if ctype in _EXT_BY_TYPE:
        return _EXT_BY_TYPE[ctype]
    subtype = ctype.split("/", 1)[1] if "/" in ctype else ctype
    cleaned = re.sub(r"[^a-z0-9]+", "", subtype.split("+")[0])
    return cleaned[:8] or "img"


def is_valid_media_filename(filename: str) -> bool:
    return bool(_FILENAME_RE.match(filename))


def mime_for_filename(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return _MIME_BY_EXT.get(ext, "application/octet-stream")


def cached_filename(image_url: str, content_type: str) -> str:
    digest = hashlib.sha1(image_url.encode("utf-8")).hexdigest()
    return f"{digest}.{extension_for(content_type)}"


# ── base64 上传：魔数嗅探与原子落盘 ─────────────────────────────────────────

UPLOAD_KINDS = ("image", "avatar")


def sniff_image_ext(data: bytes) -> str | None:
    """按文件魔数识别真实格式；不信任客户端声明的 Content-Type。"""
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if len(data) >= 6 and data[:4] == b"\x00\x00\x01\x00" and int.from_bytes(data[4:6], "little") > 0:
        return "ico"
    return None


def decode_image_base64(raw: str) -> bytes:
    """解码 raw base64 或 data:image/...;base64,... 数据 URI。"""
    if not isinstance(raw, str):
        raise ValueError("not-string")
    text = raw.strip()
    if text.lower().startswith("data:"):
        head, sep, payload = text.partition(",")
        if not sep or ";base64" not in head.lower():
            raise ValueError("data-uri")
        text = payload
    text = re.sub(r"\s+", "", text)
    if not text:
        raise ValueError("empty")
    if "-" in text or "_" in text:
        text = text.replace("-", "+").replace("_", "/")
    remainder = len(text) % 4
    if remainder == 1:
        raise ValueError("base64")
    if remainder:
        text += "=" * (4 - remainder)
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("base64") from exc


def validate_upload(raw: str, kind: str = "image", *, max_bytes: int = MAX_BYTES) -> tuple[bytes, str]:
    """校验 base64 上传：非空、≤10MB、JPEG/PNG/WebP/GIF（头像另许 ICO）。返回 (bytes, ext)。"""
    if kind not in UPLOAD_KINDS:
        raise ValueError("kind")
    data = decode_image_base64(raw)
    if not data:
        raise ValueError("empty")
    if len(data) > max_bytes:
        raise ValueError("too-large")
    ext = sniff_image_ext(data)
    allowed = {"jpg", "png", "webp", "gif"}
    if kind == "avatar":
        allowed.add("ico")
    if ext is None or ext not in allowed:
        raise ValueError("format")
    return data, ext


def upload_filename(data: bytes, ext: str) -> str:
    """按内容字节 sha1 命名，同字节同扩展名天然去重。"""
    digest = hashlib.sha1(data).hexdigest()
    return f"{digest}.{ext}"


def store_upload(images_dir: Path, data: bytes, ext: str) -> tuple[str, str]:
    """原子写入上传图片；返回 (filename, images/<filename>)。已存在同内容文件时直接复用。"""
    images_dir = Path(images_dir)
    images_dir.mkdir(parents=True, exist_ok=True)
    filename = upload_filename(data, ext)
    target = images_dir / filename
    if not target.exists():
        tmp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=images_dir, prefix=f".{filename}.", suffix=".tmp", delete=False) as fh:
                tmp_name = fh.name
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
            tmp_name = None
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
    return filename, f"images/{filename}"


def remove_image_if_unreferenced(db: Database, images_dir: Path, image_path: str | None) -> None:
    """条目删除/换图后清理本地文件；同一文件仍被任一条目的图片或头像引用时保留。"""
    if not image_path or not image_path.startswith("images/"):
        return
    filename = image_path.split("/", 1)[1]
    if not _FILENAME_RE.match(filename):
        return
    with db.read() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM feed_items WHERE image_path = ? OR avatar_path = ?",
            (image_path, image_path),
        ).fetchone()[0]
    if count:
        return
    images_root = images_dir.resolve()
    target = (images_root / filename).resolve()
    if target.parent != images_root:
        return
    try:
        target.unlink(missing_ok=True)
    except OSError:  # pragma: no cover
        log.warning("无法删除本地图片 file=%s", filename)


@dataclass
class _Job:
    guid: str
    kind: str
    url: str
    attempts: int


FetchFn = Callable[..., tuple[bytes, str]]

_KIND_COLUMNS: dict[str, tuple[str, str]] = {
    "image": ("image_path", "image_url"),
    "avatar": ("avatar_path", "avatar_url"),
}


class ImageWorker:
    """后台图片/头像缓存 worker：数据库 image_jobs 表即任务队列，重启后自动恢复。"""

    def __init__(
        self,
        db: Database,
        images_dir: Path,
        *,
        retry_base: float = RETRY_BASE_SECONDS,
        max_attempts: int = MAX_ATTEMPTS,
        timeout: float = TIMEOUT_SECONDS,
        max_bytes: int = MAX_BYTES,
        fetch: FetchFn = fetch_image,
    ):
        self.db = db
        self.images_dir = Path(images_dir)
        self.retry_base = retry_base
        self.max_attempts = max_attempts
        self.timeout = timeout
        self.max_bytes = max_bytes
        self._fetch = fetch
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ── 生命周期 ────────────────────────────────────────────────────────────
    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._recover()
        self._thread = threading.Thread(target=self._run, name="muse-feed-images", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout)

    def _recover(self) -> None:
        now = time.time()
        with self.db.write() as conn:
            # 清理已失效的任务：条目已删、对应 path 已填充、或 URL 已变更/清空。
            conn.execute(
                "DELETE FROM image_jobs WHERE NOT EXISTS ("
                "SELECT 1 FROM feed_items f WHERE f.guid = image_jobs.guid AND ("
                "(image_jobs.kind = 'image' AND f.image_path IS NULL "
                "AND f.image_url IS NOT NULL AND f.image_url <> '' AND f.image_url = image_jobs.url) OR "
                "(image_jobs.kind = 'avatar' AND f.avatar_path IS NULL "
                "AND f.avatar_url IS NOT NULL AND f.avatar_url <> '' AND f.avatar_url = image_jobs.url)))"
            )
            for kind, (path_col, url_col) in _KIND_COLUMNS.items():
                conn.execute(
                    f"INSERT OR IGNORE INTO image_jobs (guid, kind, url, attempts, next_attempt_at) "
                    f"SELECT guid, ?, {url_col}, 0, ? FROM feed_items "
                    f"WHERE {url_col} IS NOT NULL AND {url_col} <> '' AND {path_col} IS NULL",
                    (kind, now),
                )

    def enqueue(self, guid: str, url: str, kind: str = "image") -> None:
        """入队/更新任务；同 URL 的已有任务保留尝试次数与退避时间，不同 URL 重置。"""
        if kind not in _KIND_COLUMNS:
            raise ValueError(f"unknown kind: {kind}")
        path_col, url_col = _KIND_COLUMNS[kind]
        with self.db.write() as conn:
            # 条目可能已被 worker 抢先缓存（path 已填）或已换图/删除；此时不能再补回任务。
            row = conn.execute(
                f"SELECT {path_col} AS path, {url_col} AS url FROM feed_items WHERE guid = ?",
                (guid,),
            ).fetchone()
            if row is None or row["path"] or row["url"] != url:
                return
            conn.execute(
                "INSERT INTO image_jobs (guid, kind, url, attempts, next_attempt_at) "
                "VALUES (?, ?, ?, 0, ?) "
                "ON CONFLICT(guid, kind) DO UPDATE SET "
                "attempts = CASE WHEN image_jobs.url = excluded.url THEN image_jobs.attempts ELSE 0 END, "
                "next_attempt_at = CASE WHEN image_jobs.url = excluded.url THEN image_jobs.next_attempt_at ELSE excluded.next_attempt_at END, "
                "last_error = CASE WHEN image_jobs.url = excluded.url THEN image_jobs.last_error ELSE NULL END, "
                "url = excluded.url",
                (guid, kind, url, time.time()),
            )
        self._notify()

    def notify(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def _notify(self) -> None:
        with self._cond:
            self._cond.notify_all()

    # ── 调度循环 ────────────────────────────────────────────────────────────
    def _next_job(self) -> tuple[_Job | None, float | None]:
        now = time.time()
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT guid, kind, url, attempts, next_attempt_at FROM image_jobs "
                "ORDER BY next_attempt_at LIMIT 1"
            ).fetchone()
        if row is None:
            return None, None
        if row["next_attempt_at"] > now:
            return None, row["next_attempt_at"] - now
        return _Job(row["guid"], row["kind"], row["url"], row["attempts"]), 0.0

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                job, wait = self._next_job()
            except Exception:
                log.exception("image worker 读取任务失败")
                self._stop.wait(1.0)
                continue
            if job is None:
                with self._cond:
                    if self._stop.is_set():
                        break
                    timeout = 1.0 if wait is None else max(0.01, min(wait, 1.0))
                    self._cond.wait(timeout=timeout)
                continue
            try:
                self._process(job)
            except Exception as exc:
                log.warning("image worker 处理异常 guid=%s kind=%s error=%s", job.guid, job.kind, type(exc).__name__)
                self._record_failure(job, "internal")

    def _process(self, job: _Job) -> None:
        if job.kind not in _KIND_COLUMNS:
            self._delete_job(job)
            return
        path_col, url_col = _KIND_COLUMNS[job.kind]
        with self.db.read() as conn:
            row = conn.execute(
                f"SELECT {path_col} AS path, {url_col} AS url FROM feed_items WHERE guid = ?",
                (job.guid,),
            ).fetchone()
        if row is None or row["path"] or row["url"] != job.url:
            self._delete_job(job)
            return
        try:
            data, content_type = self._fetch(
                job.url, timeout=self.timeout, max_bytes=self.max_bytes
            )
        except UnsafeURLError as exc:
            # 内网/回环/非 http(s) 目标重试也不会成功，直接放弃
            log.warning("%s rejected guid=%s reason=%s", job.kind, job.guid, exc)
            self._give_up(job, f"unsafe:{exc}"[:120])
            return
        except ImageError as exc:
            log.info("%s fetch failed guid=%s attempt=%d reason=%s", job.kind, job.guid, job.attempts + 1, exc)
            self._record_failure(job, str(exc)[:120])
            return
        except Exception as exc:
            log.info("%s fetch error guid=%s attempt=%d error=%s", job.kind, job.guid, job.attempts + 1, type(exc).__name__)
            self._record_failure(job, type(exc).__name__)
            return

        filename = cached_filename(job.url, content_type)
        target = self.images_dir / filename
        self.images_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.images_dir / f".{filename}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            tmp.write_bytes(data)
            os.replace(tmp, target)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        rel_path = f"images/{filename}"
        with self.db.write() as conn:
            conn.execute(
                f"UPDATE feed_items SET {path_col} = ?, updated_at = ? "
                f"WHERE guid = ? AND {path_col} IS NULL AND {url_col} = ?",
                (rel_path, utc_now_iso(), job.guid, job.url),
            )
            conn.execute(
                "DELETE FROM image_jobs WHERE guid = ? AND kind = ? AND url = ?",
                (job.guid, job.kind, job.url),
            )
        # 条目在下载期间被删/换图、或同一文件已不再被引用时清理孤儿文件。
        remove_image_if_unreferenced(self.db, self.images_dir, rel_path)
        log.info("%s cached guid=%s file=%s bytes=%d", job.kind, job.guid, filename, len(data))

    def _delete_job(self, job: _Job) -> None:
        with self.db.write() as conn:
            conn.execute(
                "DELETE FROM image_jobs WHERE guid = ? AND kind = ? AND url = ?",
                (job.guid, job.kind, job.url),
            )

    def _give_up(self, job: _Job, reason: str) -> None:
        self._delete_job(job)
        log.warning("%s giving up guid=%s reason=%s", job.kind, job.guid, reason)

    def _record_failure(self, job: _Job, reason: str) -> None:
        attempts = job.attempts + 1
        if attempts >= self.max_attempts:
            self._give_up(job, f"attempts={attempts} {reason}")
            return
        delay = self.retry_base * (2 ** (attempts - 1))
        with self.db.write() as conn:
            conn.execute(
                "UPDATE image_jobs SET attempts = ?, next_attempt_at = ?, last_error = ? "
                "WHERE guid = ? AND kind = ? AND url = ?",
                (attempts, time.time() + delay, reason, job.guid, job.kind, job.url),
            )
