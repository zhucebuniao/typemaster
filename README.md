# Hybrid Studio

Cloudflare（Workers + Static Assets + D1）+ Colab 多模型直连隧道（Z-Image-Turbo & Breeze-TTS-2）。

## 一键拉起 Colab L4 服务

```bash
# Z-Image-Turbo + Google Drive LoRA
HTTPS_PROXY=http://127.0.0.1:1082 python3 colab/launch.py zimage --token <API_TOKEN>

# Breeze-TTS-2
HTTPS_PROXY=http://127.0.0.1:1082 python3 colab/launch.py tts --token <API_TOKEN>
```

## 可选：Mac 远程开关

```bash
HTTPS_PROXY=http://127.0.0.1:1082 python3 worker/zimage_worker.py --token <API_TOKEN>
```

## 部署前端与 Cloudflare Worker

```bash
npm run deploy
```
