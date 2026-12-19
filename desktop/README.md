# 123Cloud（Docker 版）

目录名 `desktop/` 沿用历史，实际已去掉 Electron 桌面壳，只保留 Docker 运行方式：
FastAPI 后端（`backend/`）+ Vue 管理后台（`web/`），由根目录 `Dockerfile` 构建单容器。

部署与配置见根目录 [DOCKER.md](../DOCKER.md)。
