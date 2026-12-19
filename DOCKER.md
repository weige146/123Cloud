# 123Cloud Docker 部署

123Cloud 已去掉 Electron 桌面壳，以单个 Docker 容器运行：FastAPI 后端同时提供 API、Telegram 投稿机器人轮询和 Vue 管理后台。全部后端功能保留（115 ↔ 123 搬运、投稿、影库、115 助手）。

## 快速开始

```bash
cp .env.example .env
# 编辑 .env：填入 CLOUD123_BOT_TOKEN 和 CLOUD123_TELEGRAM_ADMIN_IDS
docker compose up -d --build
docker compose ps
docker compose logs -f
```

管理后台默认只绑定本机回环地址：<http://127.0.0.1:8321/admin>

## 配置

| 环境变量 | 说明 |
| --- | --- |
| `CLOUD123_BOT_TOKEN` | Telegram 投稿机器人 Token（@BotFather 获取） |
| `CLOUD123_TELEGRAM_ADMIN_IDS` | 你的 Telegram 用户 ID，多个用逗号分隔；同时成为机器人管理员与频道主 |
| `CLOUD123_TMDB_TOKEN` | 可选，TMDB API Token；也可以之后在后台设置页填 |
| `CLOUD123_BIND_PORT` | 可选，后台在本机的端口，默认 8321 |

环境变量在容器启动时写入数据库配置；从 `.env` 删除某个变量不会清除后台里已保存的配置。

其余凭据在管理后台里配置，保存在数据目录的数据库中：

- 123 网盘授权：「设置 → 123 网盘授权」
- Telegram API ID / API Hash / Session：投稿设置页（频道发布、通知需要）
- 115 Cookie：「115 中心」扫码获取或手动填入

## 数据与备份

所有持久化数据（`cloud123.db`、登录态、任务记录、影库、日志）都在仓库目录的 `./data`，通过卷挂载到容器的 `/data`。备份时停容器后打包 `data/` 即可；迁移到新机器把 `data/` 和 `.env` 一起带走。

## 安全须知

- 管理后台/API **没有自带登录鉴权**，compose 默认只把端口绑在 `127.0.0.1`。不要直接改成 `0.0.0.0` 对公网开放。
- 远程访问请用 SSH 隧道、Tailscale 等私有网络，或在前面加带鉴权的反向代理。
- `.env` 含机器人 Token，不要提交到 Git；Token 一旦泄露，立即去 @BotFather `/revoke` 换新。
- 油猴脚本「123 助手」需要能访问本服务地址；脚本在你自己浏览器里运行时，服务地址填你访问后台用的私有地址（如 Tailscale 地址）。

## 更新

```bash
git pull
docker compose up -d --build
```

数据目录不受影响。

## 目录说明

- `desktop/backend/` — FastAPI 后端（目录名沿用历史，未改名以免破坏既有路径）
- `desktop/web/` — Vue 管理后台，构建产物由后端直接托管
- `123-helper/`、`tmdb-editor-skill/` — 配套工具，不进 Docker 镜像
