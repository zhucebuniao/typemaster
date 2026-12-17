# Z-Image Studio（Cloudflare 固定入口 + Colab L4 直连隧道）

- **固定入口**：`https://hybrid-hub.qxq-199212.workers.dev`（Cloudflare Worker 托管前端 + `API_TOKEN` 鉴权 + 透明透传 `/api/colab/*` 到当前活跃的 Colab Tunnel）
- **免 Mac 中转 & 无损原图**：Colab 启动后自带 `cloudflared` 隧道上报到 Hub，生成请求与无损 PNG 直接在浏览器 ↔ Cloudflare ↔ Colab L4 之间流转，不经过 Mac、无 1MB D1 限制。

## 一键拉起 Colab L4

```bash
HTTPS_PROXY=http://127.0.0.1:1082 python3 colab/up.py \
  --hub https://hybrid-hub.qxq-199212.workers.dev \
  --token <API_TOKEN>
```

启动完成后即可合盖/关掉 Mac，手机或电脑打开 `https://hybrid-hub.qxq-199212.workers.dev` 输入 Token 即可选 Google Drive LoRA 并生图。用完执行 `colab stop -s zimage` 释放 GPU。

## 可选：保留手机一键 Start/Stop L4

如需在手机页面上直接点 `Start L4` / `Stop L4`，可在 Mac 挂起轻量遥控器：

```bash
HTTPS_PROXY=http://127.0.0.1:1082 python3 worker/zimage_worker.py \
  --hub https://hybrid-hub.qxq-199212.workers.dev \
  --token <API_TOKEN>
```

## 部署前端与 Worker

```bash
npm run deploy
```
