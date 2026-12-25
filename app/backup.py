"""SQLite 每日备份：/data/backup/feed-YYYYMMDD.db，保留最近 7 份。"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Callable

log = logging.getLogger("muse_feed.backup")

KEEP_BACKUPS = 7
BACKUP_INTERVAL_SECONDS = 60.0
_BACKUP_RE = re.compile(r"^feed-(\d{8})\.db$")


def backup_filename(day: date) -> str:
    return f"feed-{day.strftime('%Y%m%d')}.db"


def prune_backups(backup_dir: Path, keep: int = KEEP_BACKUPS) -> list[Path]:
    """只保留按日期最新的 keep 份 feed-YYYYMMDD.db，返回被删除的文件。"""
    backup_dir = Path(backup_dir)
    if not backup_dir.is_dir():
        return []
    found: list[tuple[str, Path]] = []
    for entry in backup_dir.iterdir():
        if entry.is_file():
            match = _BACKUP_RE.match(entry.name)
            if match:
                found.append((match.group(1), entry))
    found.sort(key=lambda pair: pair[0], reverse=True)
    removed: list[Path] = []
    for _, path in found[keep:]:
        try:
            path.unlink()
            removed.append(path)
        except OSError:  # pragma: no cover
            log.warning("删除旧备份失败 file=%s", path.name)
    return removed


def write_backup(
    db_path: Path,
    backup_dir: Path,
    day: date | None = None,
    keep: int = KEEP_BACKUPS,
) -> Path:
    """用 sqlite3 backup API 生成一致性快照；先写临时文件再原子替换，成功后清理旧备份。"""
    db_path = Path(db_path)
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    day = day or datetime.now().astimezone().date()
    target = backup_dir / backup_filename(day)
    tmp = backup_dir / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        if tmp.exists():
            tmp.unlink()
        source = sqlite3.connect(str(db_path), timeout=15)
        try:
            dest = sqlite3.connect(str(tmp))
            try:
                source.backup(dest)
            finally:
                dest.close()
        finally:
            source.close()
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    prune_backups(backup_dir, keep)
    return target


class BackupScheduler:
    """后台定时器：启动时立即刷新当天备份，之后定期补齐（跨天/当天缺失）。"""

    def __init__(
        self,
        db_path: Path,
        backup_dir: Path,
        *,
        interval: float = BACKUP_INTERVAL_SECONDS,
        keep: int = KEEP_BACKUPS,
        clock: Callable[[], date] | None = None,
    ):
        self.db_path = Path(db_path)
        self.backup_dir = Path(backup_dir)
        self.interval = interval
        self.keep = keep
        self._today = clock or (lambda: datetime.now().astimezone().date())
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def backup_now(self) -> Path | None:
        try:
            path = write_backup(self.db_path, self.backup_dir, self._today(), self.keep)
            log.info("备份完成 file=%s", path.name)
            return path
        except Exception as exc:
            log.warning("备份失败 error=%s", type(exc).__name__)
            return None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        # 启动时同步刷新当天备份，保证备份在服务可用前已存在
        self.backup_now()
        self._thread = threading.Thread(target=self._run, name="muse-feed-backup", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            target = self.backup_dir / backup_filename(self._today())
            if not target.exists():
                self.backup_now()
            else:
                prune_backups(self.backup_dir, self.keep)
