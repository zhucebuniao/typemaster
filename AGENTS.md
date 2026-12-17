# Hybrid Hub

基于 **Vercel + Cloudflare (Workers/D1/R2) + 本机 Mac + Google Colab** 的个人混合云异步任务骨架。

## 目录结构

- `src/` — Vercel 前端控制台（React 18 + TypeScript + Vite）
- `hub/` — Cloudflare Worker 中枢（`cloudflare.config.ts` + D1 + 可选 R2，使用 `cf` CLI 开发与部署）
- `worker/` — 零依赖 Python 3 通用 Worker（Mac 与 Colab 共用，通过 `@handler(...)` 扩展任务）

## 常用命令

- 前端开发 / 构建 / 检查：`npm run dev`、`npm run build`、`npm run lint`
- Cloudflare Hub 开发 / 部署：`cd hub && npm run dev`、`cd hub && npm run deploy`
- 启动本机 Worker：`python3 worker/worker.py --hub <HUB_URL>`
