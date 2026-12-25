# Muse 动态推送服务（muse-feed）

Muse「动态」的接收、存储与展示：Muse 侧定时任务把动态增量推送到本服务，本服务落库、缓存配图、生成 Web 信息流与 RSS。

- 单容器、单 volume（`/data`）：SQLite（WAL）+ 图片 + 每日备份
- Python 3.12 / FastAPI / Jinja2 / 原生 JS，非 root（compose 以 `user: "1000:1000"` 运行）
- 接口：`POST /api/v1/feed/items`（推送）、`GET /api/v1/feed/items`（游标分页）、`GET /feed.xml`（RSS 2.0）、`GET /healthz`、`DELETE /api/v1/feed/items/{guid}`

## 1. 环境变量

| 变量 | 说明 | 默认 |
|---|---|---|
| `FEED_INGEST_TOKEN` | 推送鉴权令牌，必填、强随机 | 无 |
| `FEED_DATA_DIR` | 数据目录（容器内固定 `/data`） | `/data` |
| `FEED_PORT` | 监听端口 | `8080` |
| `FEED_TITLE` | 页面标题 | `市场动态` |
| `FEED_PUBLIC` | 页面是否免登录公开读（true/false） | `true` |
| `FEED_ADMIN_TOKEN` | 删除/管理接口令牌（可选） | 空=禁用管理接口 |
| `FEED_HOST_PORT` | docker compose 宿主机映射端口 | `8080` |

`FEED_PUBLIC=false` 时，页面、`/api/v1/feed/items` 读接口、`/feed.xml`、`/media` 需要 HTTP Basic（用户名任意，密码为 `FEED_ADMIN_TOKEN`）或 Bearer `FEED_ADMIN_TOKEN`；`FEED_ADMIN_TOKEN` 同时用于 `DELETE`。`FEED_ADMIN_TOKEN` 未设置时删除接口返回 404。

## 2. 生成令牌并启动（docker compose）

```bash
openssl rand -hex 32          # 输出即 FEED_INGEST_TOKEN
cp .env.example .env          # 把令牌填进 .env；.env 不提交、不进镜像
docker compose up -d --build
curl http://127.0.0.1:8080/healthz   # {"ok":true,"items":0}
```

然后浏览器打开 `http://127.0.0.1:8080/`。空库会显示空状态提示。

推送示例：

```bash
curl -sS -X POST http://127.0.0.1:8080/api/v1/feed/items \
  -H "Authorization: Bearer $FEED_INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"items":[{"guid":"muse-feed:demo-1","title":"示例动态","kicker":"副标题","category":"压电风扇","body_md":"正文支持 **Markdown** 与 [链接](https://example.com)","source_url":"https://example.com/a","image_url":"https://example.com/a.jpg","published_at":"2026-12-25T08:00:00+08:00"}]}'
```

回执 `{"created":1,"updated":0,"duplicated":0,"results":[{"guid":"...","status":"created","id":1}]}`。`dry_run: true` 只演算计数不落库。同 `guid` 重复推送幂等：新建 → `created`；只补空字段 → `updated`；无变化 → `duplicated`。

## 3. 直接构建 / docker run

```bash
mkdir -p data
docker build -t muse-feed:latest .
docker run -d --name muse-feed --restart unless-stopped \
  --user 1000:1000 \
  -p 8080:8080 \
  -e FEED_INGEST_TOKEN="<openssl rand -hex 32 的输出>" \
  -e FEED_TITLE="压电市场动态" \
  -v "$PWD/data:/data" \
  muse-feed:latest
```

`docker compose up -d --build` 与上面等价；容器内 `/data` 必须挂 volume（compose 默认 `./data:/data`）。改代码后 `docker compose up -d --build`；只改环境变量后 `docker compose up -d`。

容器以 uid/gid `1000:1000` 运行，宿主机 `./data` 必须对该用户可写。若目录已由 Docker 以 root 创建导致 `PermissionError: '/data/images'`，执行 `sudo chown -R 1000:1000 ./data` 后重启即可；部署账号 uid 不是 1000 时，把 compose 的 `user` 改成实际值。

## 4. 反向代理与 HTTPS（生产建议）

容器只监听 8080，建议由同机 Nginx/Caddy 终止 TLS，反代到 `127.0.0.1:8080`。

Nginx：

```nginx
server {
    listen 443 ssl http2;
    server_name feed.example.com;

    ssl_certificate     /etc/letsencrypt/live/feed.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/feed.example.com/privkey.pem;

    client_max_body_size 5m;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 60s;
    }
}

server {
    listen 80;
    server_name feed.example.com;
    return 301 https://$host$request_uri;
}
```

Caddy：

```
feed.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

服务启用 `--proxy-headers` 解析 `X-Forwarded-For`（仅信任来自本机回环的转发），推送限流按真实客户端 IP 计数（同 IP 每分钟 ≤60 次，超限 429）。若无反代直接公网暴露，请用防火墙限制来源。

## 5. 数据目录 / 备份 / 迁移

```
/data
├── feed.db                    # SQLite（WAL：feed.db-wal / feed.db-shm）
├── images/<sha1>.<ext>        # 本地缓存的配图
└── backup/feed-YYYYMMDD.db    # 每日自动备份，保留 7 份
```

- 每日自动备份到 `/data/backup/feed-YYYYMMDD.db`，保留 7 份（启动时也会检查补备份）。
- 迁移：停容器后把整个 `/data` 拷到新机器的对应 volume 目录（如 `./data`），重新 `docker compose up -d` 即可；数据库、图片、备份都自带。
- 手工备份：`docker compose stop muse-feed && cp -a ./data ./data-backup-$(date +%F) && docker compose start muse-feed`
- 恢复：停容器，把备份的 `feed.db` 覆盖回 `/data/feed.db`（同时删掉 `-wal`/`-shm`），再启动。

## 6. 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | /api/v1/feed/items | 推送，Authorization: Bearer <FEED_INGEST_TOKEN>；单批 ≤50 条；body {dry_run?, items:[...]} |
| GET | /api/v1/feed/items?cursor=&limit=30&category=&q= | 游标分页 JSON：{items, next_cursor}，cursor 为上一页最后一条 published_at|id |
| GET | /feed.xml | RSS 2.0，最近 100 条，kicker 副标题 + 本地图片 enclosure |
| GET | /healthz | {"ok":true,"items":N}，无需鉴权 |
| GET | /media/<filename> | 本地缓存图片 |
| DELETE | /api/v1/feed/items/{guid} | 需 Authorization: Bearer <FEED_ADMIN_TOKEN>，删条目及图片 |

推送字段：`guid`、`title`、`published_at` 必填；可选 `kicker`、`category`、`body_md`、`summary`、`source_url`、`image_url`、`avatar_url`。超长自动截断（kicker ≤200 / category ≤100 / title ≤500）；只接受 http/https 的 URL，非法 URL 置空不会让整批失败。

## 7. 本地开发与测试

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt   # Windows
# source .venv/bin/activate && pip install -r requirements-dev.txt   # Linux/macOS
.venv/Scripts/python -m pytest -q
FEED_INGEST_TOKEN="$(openssl rand -hex 32)" FEED_DATA_DIR=./data FEED_PORT=8080 .venv/Scripts/python -m app
```

## 8. 目录结构

```
app/          FastAPI 应用（config/db/ingest/feed/images/backup/ratelimit/textutil/main）
templates/    index.html（首屏服务端渲染）
static/       feed.css、feed.js（无限滚动、筛选、搜索、收藏、主题）
tests/        pytest 用例
Dockerfile / docker-compose.yml / .env.example
.github/workflows/docker.yml   CI：pytest → 构建并推送 GHCR 镜像
```

## 9. GitHub Actions 与 GHCR 镜像

仓库 [kid941005/muse-feed](https://github.com/kid941005/muse-feed) 的 `.github/workflows/docker.yml` 在 push 到 `main`、push `v*` 标签或手动运行（Actions → docker → Run workflow）时：

1. 在 Python 3.12 上安装 `requirements-dev.txt` 并运行全部 pytest；
2. 测试通过后，用 Buildx 构建 `linux/amd64` 镜像并推送到 GHCR（使用内置 `GITHUB_TOKEN`，workflow 声明 `packages: write`）。

镜像名：`ghcr.io/kid941005/muse-feed`。标签规则：

| 触发 | 生成的标签 |
|---|---|
| push `main` / 手动运行 | `main`、`latest`、`sha-<短 SHA>` |
| push `v1.2.3` 标签 | `v1.2.3`、`1.2.3`、`1.2`、`latest`、`sha-<短 SHA>` |
| Pull Request | 仅运行 pytest，不构建、不推送 |

使用 GHCR 镜像：

```bash
docker pull ghcr.io/kid941005/muse-feed:latest
mkdir -p data
docker run -d --name muse-feed --restart unless-stopped \
  --user 1000:1000 \
  -p 8080:8080 \
  -e FEED_INGEST_TOKEN="$(openssl rand -hex 32)" \
  -e FEED_TITLE="压电市场动态" \
  -v "$PWD/data:/data" \
  ghcr.io/kid941005/muse-feed:latest
```

若 GHCR 包为私有，先登录：`echo "$GHCR_TOKEN" | docker login ghcr.io -u kid941005 --password-stdin`（token 需 `read:packages`）。也可以把 `docker-compose.yml` 的 `image:` 改为 GHCR 镜像并去掉 `build: .`。
