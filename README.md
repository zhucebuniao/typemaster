# Hybrid Hub · 三端个人混合云底座

基于 **Cloudflare (Workers + Static Assets + D1/R2) + 本机 Mac + Google Colab** 的极简异步任务编排骨架。

- **单仓一体部署**：React 控制台前端与 `/api/*` Worker 合并在同一个 Cloudflare Worker 中，一条 `npm run deploy` 全量上线，天然同源、无需反代。
- **零穿透 Worker**：Mac 与 Colab 运行同一份纯 Python 3 标准库脚本，主动外呼轮询，按能力标签（`mac` / `colab` / `gpu`）领任务。
- **默认安全**：所有 API 强制 `API_TOKEN`（Cloudflare Secret）鉴权，前端无 Token 时仅显示锁屏输入框。

## 目录结构

- `cloudflare.config.ts` — Cloudflare Worker + Static Assets + D1 + Secret 配置
- `server/index.ts` — Worker API（节点心跳、任务队列、文件存储）
- `src/` — React 前端控制台
- `worker/` — 通用 Python 3 Worker（`worker.py` + `handlers.py`）

## 本地开发

```bash
# 1. 启动前后端一体开发服务（含本地 D1）
npm run dev

# 2. 启动本机 Mac Worker
python3 worker/worker.py --hub http://127.0.0.1:5173
```

## 部署到 Cloudflare

```bash
cf auth login
npm run deploy
```

部署后访问 `https://hybrid-hub.<你的子域>.workers.dev`，输入 `API_TOKEN` 解锁控制台。

## 接入 Mac / Colab Worker

```bash
# 本机 Mac（如本机需走代理可加 HTTPS_PROXY=http://127.0.0.1:1082）
python3 worker/worker.py \
  --hub https://hybrid-hub.<你的子域>.workers.dev \
  --token <API_TOKEN>

# Google Colab GPU
colab new -s hybrid-gpu --gpu T4
colab upload -s hybrid-gpu worker/handlers.py /content/handlers.py
colab upload -s hybrid-gpu worker/worker.py /content/worker.py
```

## 扩展业务

在 `worker/handlers.py` 新增一个 `@handler("my_task")` 函数即可。
