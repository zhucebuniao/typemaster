# Hybrid Hub

基于 **Cloudflare (Workers + Static Assets + D1/R2) + 本机 Mac + Google Colab** 的三端个人混合云异步任务骨架。

## 目录结构

- `src/` — React 18 + TypeScript 控制台前端（同源访问 `/api/*`）
- `server/` — Cloudflare Worker 后端 API（`/api/*` + D1 + 可选 R2 + `API_TOKEN` Secret 鉴权）
- `migrations/` — D1 数据库表结构
- `worker/` — 零依赖 Python 3 通用 Worker（Mac 与 Colab 共用，通过 `@handler(...)` 扩展任务）

## 常用命令

- 本地联调（前后端 + 本地 D1 一体启动）：`npm run dev`
- 类型检查与构建：`npm run build`、`npm run lint`
- 一键部署前后端到 Cloudflare：`npm run deploy`
- 启动本机 Worker：`python3 worker/worker.py --hub <HUB_URL> --token <API_TOKEN>`
