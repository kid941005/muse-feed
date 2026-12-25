"""环境变量配置。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


class ConfigError(RuntimeError):
    """配置不合法，启动时直接失败并给出可操作的提示。"""


def _parse_bool(raw: str | None, default: bool, name: str) -> bool:
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in ("true", "1", "yes", "on"):
        return True
    if value in ("false", "0", "no", "off"):
        return False
    raise ConfigError(f"{name} 只能是 true 或 false，当前为 {raw!r}")


@dataclass(frozen=True)
class Settings:
    ingest_token: str
    data_dir: Path
    port: int = 8080
    title: str = "动态"
    public: bool = True
    admin_token: str = ""
    column_width: int = 960
    show_meta: bool = False
    discuss_mode: str = "why"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "feed.db"

    @property
    def images_dir(self) -> Path:
        return self.data_dir / "images"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backup"


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    ingest_token = (env.get("FEED_INGEST_TOKEN") or "").strip()
    if not ingest_token:
        raise ConfigError("FEED_INGEST_TOKEN 未设置：请用 `openssl rand -hex 32` 生成强随机令牌后通过环境变量传入")
    admin_token = (env.get("FEED_ADMIN_TOKEN") or "").strip()
    public = _parse_bool(env.get("FEED_PUBLIC"), True, "FEED_PUBLIC")
    if not public and not admin_token:
        raise ConfigError("FEED_PUBLIC=false 时必须同时设置 FEED_ADMIN_TOKEN，否则页面与读取接口无人可访问")
    raw_port = (env.get("FEED_PORT") or "8080").strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ConfigError(f"FEED_PORT 必须是整数，当前为 {raw_port!r}") from exc
    if not 1 <= port <= 65535:
        raise ConfigError(f"FEED_PORT 必须在 1..65535 之间，当前为 {port}")
    raw_width = (env.get("FEED_COLUMN_WIDTH") or "960").strip()
    try:
        column_width = int(raw_width)
    except ValueError as exc:
        raise ConfigError(f"FEED_COLUMN_WIDTH 必须是整数，当前为 {raw_width!r}") from exc
    if not 1 <= column_width <= 10000:
        raise ConfigError(f"FEED_COLUMN_WIDTH 必须在 1..10000 之间，当前为 {column_width}")
    show_meta = _parse_bool(env.get("FEED_SHOW_META"), False, "FEED_SHOW_META")
    discuss_mode = (env.get("FEED_DISCUSS_MODE") or "why").strip().lower()
    if discuss_mode not in ("source", "why"):
        raise ConfigError(f"FEED_DISCUSS_MODE 只能是 source 或 why，当前为 {discuss_mode!r}")
    data_dir = Path((env.get("FEED_DATA_DIR") or "/data").strip() or "/data")
    title = (env.get("FEED_TITLE") or "").strip() or "动态"
    return Settings(
        ingest_token=ingest_token,
        data_dir=data_dir,
        port=port,
        title=title,
        public=public,
        admin_token=admin_token,
        column_width=column_width,
        show_meta=show_meta,
        discuss_mode=discuss_mode,
    )
