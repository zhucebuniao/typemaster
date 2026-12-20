# Hybrid Studio

纯 **Colab Web + Cloudflare Hub** 架构的多模型推理工作台，支持 **Z-Image-Turbo**（文生图 + Google Drive LoRA）与 **Breeze-TTS-2**（语音合成 / 音色设计 / 声音克隆），无需本机常驻进程。

- **Colab 启动入口**：[`colab/studio.ipynb`](./colab/studio.ipynb)（在 Web 端离线状态下也可通过右上角状态胶囊里的 **Open Colab** 直接跳转）

## 架构概览

1. **Cloudflare Hub（`server/index.ts` + `index.html`）**
   - Workers + Static Assets 托管移动端友好的单页前端，D1 存储当前活跃的 GPU 隧道地址与状态。
   - `/api/gpu/*` 透明反代到 Colab 网关，支持异步任务轮询与 HTTP `Range` 音视频流式播放。
2. **Colab GPU Gateway（`colab/gateway.py`）**
   - 维护单条 `cloudflared` Quick Tunnel 并定时向 Hub 上报心跳与模型状态。
   - 使用 `uv venv` 为不同模型隔离运行环境，按需热切换并独占显存，同时在切换模型期间保留历史产物与媒体文件访问。
3. **模型 Worker**
   - `colab/zimage.py`：`Tongyi-MAI/Z-Image-Turbo`，输出 WebP 原图与缩略图，自动扫描挂载的 Google Drive 中的 `.safetensors` LoRA 及同目录 `config.yaml` 里的 `trigger_word`。
   - `colab/breeze_tts.py`：`BreezeBlue/Breeze-TTS-2`，支持普通合成、自然语言音色设计（CFG）与参考音频克隆。

## 快速开始

### 1. 配置 Colab Secrets

在 Google Colab 左侧栏点击 **🔑 Secrets**，添加一条密钥并开启 **Notebook access**：

| Name | Value |
| --- | --- |
| `HUB_TOKEN` | 与 Cloudflare Worker 中 `API_TOKEN` 一致的访问令牌 |

### 2. 启动 GPU 网关

1. 在 Google Colab 中打开 [`colab/studio.ipynb`](./colab/studio.ipynb)，运行时选择 GPU（推荐 **L4**）。
2. 按需调整表单参数：
   - `HUB_URL`：Cloudflare Hub 地址（默认已填）
   - `AUTO_MODEL`：启动后自动预加载的模型（`zimage` / `tts` / 留空）
   - `MOUNT_DRIVE`：是否挂载 Google Drive 以扫描 LoRA（默认 `True`）
3. 运行单元格，等待日志输出 `[gpu] tunnel registered` 即可。

### 3. 打开 Web 端使用

访问部署好的 Cloudflare Workers 域名，输入 `API_TOKEN` 解锁：

- 顶部切换 **Image** / **TTS** 模式，首次切换到未加载模型时会自动在 Colab 上热切换。
- 点击右上角状态胶囊可查看 GPU 状态、跳转 Colab 或卸载当前模型释放显存。
- 用完直接在 Colab 中断运行或断开运行时即可。

## Google Drive LoRA 约定

挂载 Google Drive 后，`zimage.py` 会递归扫描 `/content/drive/MyDrive`（可通过环境变量 `LORA_DIR` 覆盖）下的 `.safetensors` 文件；若同目录存在 `config.yaml` 且包含 `trigger_word: ...`，前端会自动显示一键插入触发词标签。

## 部署 Cloudflare Hub

```bash
npm install
npm run deploy
```

> 需在 Cloudflare 中绑定 D1 数据库 `hybrid-hub-db` 并配置 Secret `API_TOKEN`（见 `cloudflare.config.ts`）。

## 目录结构

```text
├── index.html            # 前端单页应用
├── server/index.ts       # Cloudflare Worker（鉴权、隧道注册、反代）
├── cloudflare.config.ts  # Workers & D1 配置
└── colab/
    ├── studio.ipynb      # Colab Web 一键启动入口
    ├── gateway.py        # 单隧道网关 + uv 环境隔离与模型热切换
    ├── base.py           # Worker 通用 HTTP / 异步队列 / Range 服务基类
    ├── zimage.py         # Z-Image-Turbo + Drive LoRA Worker
    └── breeze_tts.py     # Breeze-TTS-2 Worker
```
