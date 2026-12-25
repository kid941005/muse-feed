# Muse 动态推送服务（muse-feed）

Muse「动态」的接收、存储与展示：Muse 侧定时任务把动态增量推送到本服务，本服务落库、缓存配图与头像、生成 Web 信息流与 RSS。

- 单容器、单 volume（`/data`）：SQLite（WAL）+ 图片/头像缓存 + 每日备份
- Python 3.12 / FastAPI / Jinja2 / 原生 JS，非 root（compose 以 `user: "1000:1000"` 运行）
- 推送接口 `POST /api/v1/feed/items`，读取接口 `GET /api/v1/feed/items`，RSS `GET /feed.xml`，健康检查 `GET /healthz`
- 配置直接内联在 `docker-compose.yml`，不使用 `.env`、`env_file` 或 `${VAR}` 插值

## 1. 环境变量

| 变量 | 说明 | 默认 |
|---|---|---|
| `FEED_INGEST_TOKEN` | 推送/批量删除鉴权令牌，必填、强随机 | 无 |
| `FEED_DATA_DIR` | 数据目录（容器内固定 `/data`） | `/data` |
| `FEED_PORT` | 监听端口 | `8080` |
| `FEED_TITLE` | 页面标题 | `动态` |
| `FEED_COLUMN_WIDTH` | 信息流列宽（px），整数 1–10000 | `960` |
| `FEED_SHOW_META` | 是否显示「分类 · 域名」meta 行（true/false） | `false` |
| `FEED_DISCUSS_MODE` | 「讨论」按钮模式：`why` 展开推荐理由，`source` 跳转原文 | `why` |
| `FEED_PUBLIC` | 页面是否免登录公开读（true/false） | `true` |
| `FEED_ADMIN_TOKEN` | 管理/删除接口令牌（可选） | 空=禁用管理接口 |

`FEED_PUBLIC=false` 时，页面、读接口、`/feed.xml`、`/media` 需要 HTTP Basic（用户名任意，密码为 `FEED_ADMIN_TOKEN`）或 Bearer `FEED_ADMIN_TOKEN`；`FEED_ADMIN_TOKEN` 同时用于 `DELETE /api/v1/feed/items/{guid}`，未设置时该接口返回 404。`/healthz` 与 `/theme.css` 始终可访问。非法 `FEED_COLUMN_WIDTH` / `FEED_SHOW_META` / `FEED_DISCUSS_MODE` 会启动失败并报配置错误。

## 2. 生成令牌并启动（docker compose）

配置直接写在 `docker-compose.yml`，**不要创建 `.env`**。首次使用把 `environment.FEED_INGEST_TOKEN` 的占位符 `CHANGE_ME_openssl_rand_hex_32` 替换成真实令牌，按需修改端口、标题、列宽等：

```bash
openssl rand -hex 32          # 输出即 FEED_INGEST_TOKEN；也可用作 FEED_ADMIN_TOKEN
# 编辑 docker-compose.yml，直接替换占位符与各项配置
docker compose up -d --build
curl http://127.0.0.1:8080/healthz   # {"ok":true,"items":0}
```

含真实令牌的 compose 只保存在本地或部署服务器，**不要提交到公开仓库**；仓库里的模板只保留占位符。改代码后 `docker compose up -d --build`；只改环境变量后 `docker compose up -d`。然后浏览器打开 `http://127.0.0.1:8080/`，空库会显示空状态提示。

推送示例：

```bash
curl -sS -X POST http://127.0.0.1:8080/api/v1/feed/items \
  -H "Authorization: Bearer $FEED_INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"items":[{"guid":"muse-feed:demo-1","title":"示例动态","kicker":"副标题","category":"产品动态","body_md":"正文支持 **Markdown** 与 [链接](https://example.com)","summary":"一句话摘要","source_url":"https://example.com/a","image_url":"https://example.com/a.jpg","avatar_url":"https://example.com/logo.png","stats":[{"label":"频率","value":"24 kHz"}],"why_shown":"与你关注的风扇噪声相关","content_hash":"sha256:...","source_updated_at":"2026-12-25T08:00:00+08:00","published_at":"2026-12-25T08:00:00+08:00"}]}'
```

回执 `{"created":1,"updated":0,"duplicated":0,"results":[{"guid":"...","status":"created","id":1}]}`。`dry_run: true` 只演算计数不落库、不写图片文件、不入队（新建项 `id` 为 `null`）。

## 3. 直接构建 / docker run

```bash
mkdir -p data
docker build -t muse-feed:latest .
docker run -d --name muse-feed --restart unless-stopped \
  --user 1000:1000 \
  -p 8080:8080 \
  -e FEED_INGEST_TOKEN="<openssl rand -hex 32 的输出>" \
  -e FEED_TITLE="动态" \
  -e FEED_COLUMN_WIDTH="960" \
  -e FEED_SHOW_META="false" \
  -e FEED_DISCUSS_MODE="why" \
  -v "$PWD/data:/data" \
  muse-feed:latest
```

容器内 `/data` 必须挂 volume（compose 默认 `./data:/data`）。容器以 uid/gid `1000:1000` 运行，宿主机 `./data` 必须对该用户可写。若目录已由 Docker 以 root 创建导致 `PermissionError: '/data/images'`，执行 `sudo chown -R 1000:1000 ./data` 后重启即可；部署账号 uid 不是 1000 时，把 compose 的 `user` 改成实际值。

## 4. 反向代理与 HTTPS（生产建议）

容器只监听 8080，建议由同机 Nginx/Caddy 终止 TLS，反代到 `127.0.0.1:8080`。

Nginx：

```nginx
server {
    listen 443 ssl http2;
    server_name feed.example.com;

    ssl_certificate     /etc/letsencrypt/live/feed.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/feed.example.com/privkey.pem;

    client_max_body_size 110m;   # 推送支持 base64 直传图片，单请求上限 100MB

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

服务启用 `--proxy-headers` 解析 `X-Forwarded-For`（仅信任来自本机回环的转发），推送限流按真实客户端 IP 计数（同 IP 每分钟 ≤60 次，超限 429 并带 `Retry-After`）。若无反代直接公网暴露，请用防火墙限制来源。

## 5. 数据目录 / 备份 / 迁移 / 升级

```
/data
├── feed.db                    # SQLite（WAL：feed.db-wal / feed.db-shm）
├── images/<sha1>.<ext>        # 本地缓存的配图与头像
└── backup/feed-YYYYMMDD.db    # 每日自动备份，保留 7 份
```

- 缓存文件名：外链图片为 `sha1(url).<ext>`；base64 直传图片为 `sha1(bytes).<ext>`。
- 每日自动备份到 `/data/backup/feed-YYYYMMDD.db`，保留 7 份（启动时也会检查补备份）。
- 迁移：停容器后把整个 `/data` 拷到新机器的对应 volume 目录（如 `./data`），重新 `docker compose up -d` 即可；数据库、图片、头像、备份都自带。
- 手工备份：`docker compose stop muse-feed && cp -a ./data ./data-backup-$(date +%F) && docker compose start muse-feed`
- 恢复：停容器，把备份的 `feed.db` 覆盖回 `/data/feed.db`（同时删掉 `-wal`/`-shm`），再启动。
- 旧库升级：新版本启动时自动迁移——为 `feed_items` 补齐新列，把旧 `image_jobs` 迁为泛化的 `image`/`avatar` 任务表，并把旧分类标签收敛为四类、回填 `actionable` 标记，可重复执行；建议升级前先停容器备份 `data/`。

## 6. 推送字段与更新规则

必填：`guid`、`title`、`published_at`（带时区的 ISO 8601，统一存 UTC）。可选：`kicker`（≤200）、`category`（四类标签之一，见下）、`body_md`（Markdown，渲染时清洗）、`summary`（纯文本 ≤600，未提供时由正文派生）、`source_url`、`stats`、`why_shown`、`content_hash`、`source_updated_at`、`image_url`、`avatar_url`、`image_base64`、`avatar_base64`。`title` 超长截断到 500；只接受 http/https 的 URL，非法 URL 置空，不会让整批失败。

- 分类标签固定为四类（顺序固定）：`友商信息`、`产品动态`、`终端应用`、`前沿趋势`。推送时可直接传这四类；为兼容旧推送，旧分类名和关键词会自动映射，未知值归入 `产品动态`：
  - `友商信息` 🏭：友商动态、友商观察、竞品动态等；
  - `产品动态` 🚀：压电风扇/微泵/液泵/气泵、驱动芯片、选型决策、待核信息及各类产品/器件/新品发布；
  - `终端应用` 📱：手机散热、客户端及终端应用场景；
  - `前沿趋势` 🔭：论文、压电专利/专利、研究、行业趋势等。
  - 入库时保存收敛后的 `category`；读接口与 RSS 的 `<category>` 只输出这四类。`actionable`（是否显示「立即开始」）按**原始分类**是否含 `确认/待核/选型/决策/行动/待办` 计算并随库保存，因此 `待核信息`、`选型决策` 收敛为 `产品动态` 后仍保持行动类。
- `stats`：`[{"label":"...","value":"..."}]`，label/value 可为字符串或数字（布尔及空值跳过），接口统一返回字符串；非法项跳过。
- `source_updated_at`：带时区的 ISO 8601，统一为 UTC；无时区或非法则忽略。
- `image_base64` / `avatar_base64`：接受裸 base64 或 `data:image/...;base64,...`；图片限 JPEG/PNG/GIF/WebP，头像额外允许 ICO；单张 ≤10MB。合法 base64 优先于 URL 并立即落盘到本地 `/media`（同时保留合法 URL 仅作来源记录）。提供了 base64 但非法时只拒该媒体字段（回执该项带 `image_rejected: true` / `avatar_rejected: true`），该字段 URL 也置空、不回退下载，不影响整条/整批入库。空串或纯空白视为未提供 base64。
- 外链图片/头像异步缓存：校验目标为公网地址（拒绝内网/回环/保留地址，防 SSRF）、超时 10s、`image/*`、≤10MB，失败指数退避重试最多 5 次；页面、API、RSS 只引用本地 `/media/<file>`，不暴露原始外链。
- 幂等 upsert：新 `guid` → `created`；同 `guid` 且本次提供非空 `content_hash` 与已存值不同 → `updated`，覆盖标题、眉题、分类、正文、摘要、原文链接、`stats`、`why_shown`、`content_hash`、`source_updated_at`；`published_at`、`created_at` 永不改动。
- 媒体更新：hash 变化时，提供合法新 base64 则替换为新图/新头像并清理旧文件（无引用时）；未提供新 base64 且 URL 与旧值相同则保留旧缓存；无媒体或 URL 变化则清空旧媒体并按新 URL 重新缓存。
- `content_hash` 相同或未提供（兼容旧格式）时只补空：不覆盖已有非空字段，仅补齐空字段与缺失媒体，有变化记 `updated`，否则 `duplicated`。
- 整批校验：单批最多 50 条；任一条缺必填字段/类型非法 → 422 整批不落库；请求体上限 100MB，超限 413。

## 7. 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/feed/items` | 推送，`Authorization: Bearer <FEED_INGEST_TOKEN>`；body `{dry_run?, items:[...]}`；同 IP 60 次/分 |
| POST | `/api/v1/feed/items/delete` | 批量删除同步，Bearer ingest 令牌；body `{"guids":["..."]}`；返回 `{"deleted":N,"missing":M}`；清理无引用图片/头像 |
| GET | `/api/v1/feed/items?cursor=&limit=30&category=&q=` | 游标分页 JSON `{items, next_cursor}`，`limit` 1–100；`category` 为四类标签之一（旧分类值自动映射，如 `论文`→`前沿趋势`）；`q` 匹配标题/眉题/分类/摘要/正文 |
| GET | `/` | Web 信息流（首屏服务端渲染，支持 `?category=&q=`） |
| GET | `/feed.xml` | RSS 2.0，最近 100 条，kicker 副标题 + 本地图片 enclosure |
| GET | `/healthz` | `{"ok":true,"items":N}`，无需鉴权 |
| GET | `/media/<filename>` | 本地缓存配图/头像 |
| GET | `/theme.css` | 动态列宽样式（`--column-width`），配合严格 CSP 使用 |
| DELETE | `/api/v1/feed/items/{guid}` | 需 `Authorization: Bearer <FEED_ADMIN_TOKEN>`，删条目并清理无引用图片/头像；未配置返回 404 |

读接口返回的条目含：`id`、`guid`、`title`、`kicker`、`category`（四类之一或 null）、`body_md`、`body_html`、`summary`、`source_url`、本地化的 `image_url`/`avatar_url`、`stats`、`why_shown`、`content_hash`、`source_updated_at`、`body_long`（纯文本 >1200 字）、`actionable`（行动类标记，按原始分类的 确认/待核/选型/决策/行动/待办 计算并随库保存）、`published_at`、`created_at`、`updated_at`、`icon`（四类图标 🏭/🚀/📱/🔭）、`initial`、`source_domain`、`relative_time`、`full_time`。

## 8. Web 页面行为

- 居中列宽由 `FEED_COLUMN_WIDTH` 控制（默认 960px，`/theme.css` 下发，兼容 CSP `style-src 'self'`）；分类图标、34px 头像、标题 16px/650、正文 15px/1.7。
- 筛选面板常驻显示（不提供折叠按钮；分类 chips 固定为「全部」+ 友商信息、产品动态、终端应用、前沿趋势 四类，按此顺序展示、与条数无关，窄屏自动换行以保证四类都可见；另有搜索框）；筛选/搜索走 JSON 接口并同步 URL query，支持浏览器前进后退，旧分类链接自动映射到新类。
- 无限滚动：首屏 30 条，滚动到底按游标加载，状态显示「加载中… / 没有更多了」；空态提示。
- 条目：`stats` 两列指标表；`why_shown` 折叠面板；长正文（>1200 字）默认折叠 6 行可展开；配图限高 420px、圆角 16px、懒加载，破图时兜底隐藏；`FEED_SHOW_META=true` 显示「分类 · 域名」。
- 「更多」菜单：打开原文、复制链接、复制标题（含非 HTTPS 回退与 toast）；「♡ 收藏」写入 `localStorage`（键 `muse-feed:favorites`）；「讨论」按 `FEED_DISCUSS_MODE` 展开「为什么看到这条」或跳转原文；`actionable` 为真（原始分类含 确认/待核/选型/决策/行动/待办）的条目显示「立即开始」。
- 跟随系统浅色/深色（`prefers-color-scheme`）；≤640px 窄屏标题 15px、配图限高 260px、头像 30px，无横向溢出；相对时间每分钟刷新。
- 严格 CSP（无内联脚本/样式），HTML 清洗后渲染 Markdown，外链 `rel="noopener noreferrer" target="_blank"`。

## 9. 本地开发与测试

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt   # Windows
# source .venv/bin/activate && pip install -r requirements-dev.txt   # Linux/macOS
.venv/Scripts/python -m pytest -q
FEED_INGEST_TOKEN="$(openssl rand -hex 32)" FEED_DATA_DIR=./data FEED_PORT=8080 .venv/Scripts/python -m app
```

测试覆盖：字段规范化与截断、幂等/补空、`content_hash` 覆盖、base64 上传与拒绝、外链图片与头像缓存/SSRF/重试、批量删除、限流、分页/筛选、RSS、备份、页面与 CSP、旧库迁移等，共 87 个用例。

## 10. 目录结构

```
app/          FastAPI 应用（config/db/ingest/feed/images/backup/ratelimit/textutil/main）
templates/    index.html（首屏服务端渲染）
static/       feed.css、feed.js（筛选、无限滚动、收藏、更多菜单、讨论、主题）
tests/        pytest 用例
Dockerfile / docker-compose.yml
.github/workflows/docker.yml   CI：pytest → 构建并推送 GHCR 镜像
```

## 11. GitHub Actions 与 GHCR 镜像

仓库 [kid941005/muse-feed](https://github.com/kid941005/muse-feed) 的 `.github/workflows/docker.yml` 在 push 到 `main`、push `v*` 标签或手动运行（Actions → docker → Run workflow）时：

1. 在 Python 3.12 上安装 `requirements-dev.txt` 并运行全部 pytest；
2. 测试通过后，用 Buildx 构建 `linux/amd64` 镜像并推送到 GHCR（使用内置 `GITHUB_TOKEN`，workflow 声明 `packages: write`）。

镜像名：`ghcr.io/kid941005/muse-feed`。标签规则：

| 触发 | 生成的标签 |
|---|---|
| push `main` / 手动运行 | `main`、`latest`、`sha-<短 SHA>` |
| push `v1.2.3` 标签 | `v1.2.3`、`1.2.3`、`1.2`、`latest`、`sha-<短 SHA>` |
| Pull Request | 仅运行 pytest，不构建、不推送 |

使用 GHCR 镜像部署时，把 `docker-compose.yml` 的 `image:` 改为 `ghcr.io/kid941005/muse-feed:latest` 并删掉 `build: .`，其余内联配置不变：

```bash
docker compose pull
docker compose up -d
```

若 GHCR 包为私有，先登录：`echo "$GHCR_TOKEN" | docker login ghcr.io -u kid941005 --password-stdin`（token 需 `read:packages`）。也可以直接用 `docker run`：

```bash
docker pull ghcr.io/kid941005/muse-feed:latest
mkdir -p data
docker run -d --name muse-feed --restart unless-stopped \
  --user 1000:1000 \
  -p 8080:8080 \
  -e FEED_INGEST_TOKEN="<强随机令牌>" \
  -e FEED_TITLE="动态" \
  -v "$PWD/data:/data" \
  ghcr.io/kid941005/muse-feed:latest
```
