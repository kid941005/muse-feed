"""python -m app 入口。"""

from __future__ import annotations

import logging

import uvicorn

from .config import ConfigError, load_settings
from .main import create_app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = load_settings()
    except ConfigError as exc:
        raise SystemExit(f"配置错误：{exc}")
    app = create_app(settings)
    # 不打印任何令牌；uvicorn 访问日志只含方法、路径、状态码
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=settings.port,
        proxy_headers=True,
        server_header=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
