# Z-Image Studio

纯静态前端（Vercel） + Cloudflare Hub（Workers + D1） + 本机 Mac 调度器 + Google Colab L4（Z-Image-Turbo + Google Drive LoRA）。

## 启动本机 Mac Worker

```bash
HTTPS_PROXY=http://127.0.0.1:1082 python3 worker/zimage_worker.py \
  --hub https://typemaster-alpha.vercel.app/hub \
  --token <API_TOKEN>
```

上线后访问 `https://typemaster-alpha.vercel.app`，输入 `API_TOKEN` 解锁即可：
1. 自动扫描 Google Drive（`~/.config/colab-cli/gdrive-sa.json`）里的 `.safetensors` LoRA 与 `trigger_word`
2. 一键 `Start L4` 启动 Colab L4 并预加载 `Tongyi-MAI/Z-Image-Turbo`
3. 选择 LoRA、输入 Prompt 生成并在线预览下载
4. 用完一键 `Stop L4` 释放 GPU
