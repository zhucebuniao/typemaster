# Z-Image Studio

纯三端架构：**Cloudflare（Workers + Static Assets + D1）+ 本机 Mac + Google Colab L4（Z-Image-Turbo + Google Drive LoRA）**。

## 部署到 Cloudflare

```bash
npm install
npm run deploy
```

## 启动本机 Mac Worker

```bash
HTTPS_PROXY=http://127.0.0.1:1082 python3 worker/zimage_worker.py \
  --hub https://hybrid-hub.qxq-199212.workers.dev \
  --token <API_TOKEN>
```

访问 `https://hybrid-hub.qxq-199212.workers.dev`，输入 `API_TOKEN` 解锁后即可扫描 Google Drive LoRA、一键启停 Colab L4 并生图。
