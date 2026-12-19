# Hybrid Studio（Cloudflare 固定入口 + Colab 多模型直连隧道）

- **固定入口**：`https://hybrid-hub.qxq-199212.workers.dev`
- **多服务路由**：`/api/colab/*`（Z-Image）、`/api/service/:service/*`（Breeze-TTS-2 及后续视频/音频模型），支持 HTTP `Range` 流式播放与异步任务不超时。

## 一键拉起 Z-Image-Turbo（Colab L4）

```bash
HTTPS_PROXY=http://127.0.0.1:1082 python3 colab/up.py \
  --hub https://hybrid-hub.qxq-199212.workers.dev \
  --token <API_TOKEN>
```

## 一键拉起 Breeze-TTS-2（Colab T4 / L4）

```bash
HTTPS_PROXY=http://127.0.0.1:1082 python3 colab/up_tts.py \
  --gpu T4 \
  --hub https://hybrid-hub.qxq-199212.workers.dev \
  --token <API_TOKEN>
```

支持 Plain TTS、Voice Design（自然语言描述音色 + CFG）与 Voice Clone（上传参考音频 + 原文），支持 `[笑]` / `[叹气]` / `(laugh)` 语音事件。用完执行 `colab stop -s breeze-tts` 释放 GPU。

## 部署前端与 Cloudflare Worker

```bash
npm run deploy
```
