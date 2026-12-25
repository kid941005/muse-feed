"""配图异步下载缓存：SSRF 防护、大小/类型限制、指数退避重试。"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import re
import socket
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


def remove_image_if_unreferenced(db: Database, images_dir: Path, image_path: str | None) -> None:
    """条目删除后清理本地图片；同一文件仍被其它条目引用时保留。"""
    if not image_path or not image_path.startswith("images/"):
        return
    filename = image_path.split("/", 1)[1]
    if not _FILENAME_RE.match(filename):
        return
    with db.read() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM feed_items WHERE image_path = ?", (image_path,)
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
    image_url: str
    attempts: int


FetchFn = Callable[..., tuple[bytes, str]]


class ImageWorker:
    """后台图片缓存 worker：数据库 image_jobs 表即任务队列，重启后自动恢复。"""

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
            conn.execute(
                "DELETE FROM image_jobs WHERE guid NOT IN ("
                "SELECT guid FROM feed_items WHERE image_url IS NOT NULL AND image_url <> '' "
                "AND image_path IS NULL)"
            )
            conn.execute(
                "INSERT OR IGNORE INTO image_jobs (guid, image_url, attempts, next_attempt_at) "
                "SELECT guid, image_url, 0, ? FROM feed_items "
                "WHERE image_url IS NOT NULL AND image_url <> '' AND image_path IS NULL",
                (now,),
            )

    def enqueue(self, guid: str, image_url: str) -> None:
        with self.db.write() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO image_jobs (guid, image_url, attempts, next_attempt_at) "
                "VALUES (?, ?, 0, ?)",
                (guid, image_url, time.time()),
            )
        with self._cond:
            self._cond.notify_all()

    # ── 调度循环 ────────────────────────────────────────────────────────────
    def _next_job(self) -> tuple[_Job | None, float | None]:
        now = time.time()
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT guid, image_url, attempts, next_attempt_at FROM image_jobs "
                "ORDER BY next_attempt_at LIMIT 1"
            ).fetchone()
        if row is None:
            return None, None
        if row["next_attempt_at"] > now:
            return None, row["next_attempt_at"] - now
        return _Job(row["guid"], row["image_url"], row["attempts"]), 0.0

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
                log.warning("image worker 处理异常 guid=%s error=%s", job.guid, type(exc).__name__)
                self._record_failure(job, "internal")

    def _process(self, job: _Job) -> None:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT image_path FROM feed_items WHERE guid = ?", (job.guid,)
            ).fetchone()
        if row is None or row["image_path"]:
            with self.db.write() as conn:
                conn.execute("DELETE FROM image_jobs WHERE guid = ?", (job.guid,))
            return
        try:
            data, content_type = self._fetch(
                job.image_url, timeout=self.timeout, max_bytes=self.max_bytes
            )
        except UnsafeURLError as exc:
            # 内网/回环/非 http(s) 目标重试也不会成功，直接放弃
            log.warning("image rejected guid=%s reason=%s", job.guid, exc)
            self._give_up(job, f"unsafe:{exc}"[:120])
            return
        except ImageError as exc:
            log.info("image fetch failed guid=%s attempt=%d reason=%s", job.guid, job.attempts + 1, exc)
            self._record_failure(job, str(exc)[:120])
            return
        except Exception as exc:
            log.info("image fetch error guid=%s attempt=%d error=%s", job.guid, job.attempts + 1, type(exc).__name__)
            self._record_failure(job, type(exc).__name__)
            return

        filename = cached_filename(job.image_url, content_type)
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
                "UPDATE feed_items SET image_path = ?, updated_at = ? "
                "WHERE guid = ? AND image_path IS NULL",
                (rel_path, utc_now_iso(), job.guid),
            )
            conn.execute("DELETE FROM image_jobs WHERE guid = ?", (job.guid,))
        # 条目在下载期间被删、或同一文件已不再被引用时清理孤儿文件。
        remove_image_if_unreferenced(self.db, self.images_dir, rel_path)
        log.info("image cached guid=%s file=%s bytes=%d", job.guid, filename, len(data))

    def _give_up(self, job: _Job, reason: str) -> None:
        with self.db.write() as conn:
            conn.execute("DELETE FROM image_jobs WHERE guid = ?", (job.guid,))
        log.warning("image giving up guid=%s reason=%s", job.guid, reason)

    def _record_failure(self, job: _Job, reason: str) -> None:
        attempts = job.attempts + 1
        if attempts >= self.max_attempts:
            self._give_up(job, f"attempts={attempts} {reason}")
            return
        delay = self.retry_base * (2 ** (attempts - 1))
        with self.db.write() as conn:
            conn.execute(
                "UPDATE image_jobs SET attempts = ?, next_attempt_at = ?, last_error = ? WHERE guid = ?",
                (attempts, time.time() + delay, reason, job.guid),
            )
