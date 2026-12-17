# Hybrid Hub · 个人混合云底座

基于 **Vercel + Cloudflare (Workers/D1/R2) + 本机 Mac + Google Colab** 的最小可复用异步任务编排骨架。

核心设计：**Worker 主动外呼拉取（Outbound Polling）**——Mac 和 Colab 都不需要公网 IP 或内网穿透，同一份零依赖 Python 代码按能力标签（`mac` / `colab` / `gpu`）接入 Cloudflare 中枢；大文件通过 R2 中转，节点离线时任务留在 D1 队列中，上线自动消费。

## 目录结构

- `hub/` — Cloudflare Worker + D1 + R2 中枢网关（`cloudflare.config.ts`）
- `worker/` — 通用 Python 3 Worker（零第三方依赖，Mac / Colab 通用）
  - `worker/worker.py` — 心跳、任务拉取、结果回传主循环
  - `worker/handlers.py` — 任务处理器注册表（新增业务只需加一个 `@handler("...")` 函数）
- `src/` — Vercel 前端控制台（节点状态、任务派发、R2 文件上传、结果查看）

## 本地跑通全流程

```bash
# 1. 启动 Cloudflare Hub（本地模拟 D1 + R2，端口 8787）
cd hub && npm run dev

# 2. 启动本机 Mac Worker
python3 worker/worker.py --hub http://127.0.0.1:8787

# 3. 启动前端控制台（端口 5173）
npm run dev
```

打开 `http://127.0.0.1:5173`，即可看到 Mac 节点上线并派发 `ping` / `sysinfo` / `gpu_check` / `echo_file`（走 R2 上传与回传）任务。

## 部署到云端并接入 Colab GPU

### 1. 部署 Cloudflare Hub

```bash
cf auth login
cd hub && npm run deploy
```

部署后拿到公网地址（如 `https://hybrid-hub.<你的子域>.workers.dev`）。如需鉴权，在 `hub/cloudflare.config.ts` 或通过 `npx wrangler secret put API_TOKEN --name hybrid-hub` 设置 `API_TOKEN`。

### 2. 部署前端到 Vercel

推送仓库到 GitHub 即可由 Vercel 自动构建；可在 Vercel 环境变量中设置 `VITE_HUB_URL` 指向 Hub 地址（或在页面右上角 `Connection` 随时修改）。

### 3. 接入 Google Colab GPU Worker

```bash
# 创建带 GPU 的 Colab 会话
colab new -s gpu-worker --gpu T4

# 上传通用 Worker 并启动（自动识别 CUDA GPU 并打上 colab,gpu 标签）
colab upload -s gpu-worker worker/handlers.py /content/handlers.py
colab upload -s gpu-worker worker/worker.py /content/worker.py
colab exec -s gpu-worker "!python3 /content/worker.py --hub https://hybrid-hub.<你的子域>.workers.dev --token <YOUR_TOKEN>"
```

## 扩展新业务

只需在 `worker/handlers.py` 里新增一个函数：

```python
@handler("my_task")
def handle_my_task(payload: dict, ctx: WorkerContext) -> dict:
    # 可通过 ctx.download_file(key) / ctx.upload_file(...) 读写 R2
    return {"ok": True}
```
