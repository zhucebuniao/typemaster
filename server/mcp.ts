import { listFishVoices, synthesizeAndStoreFishClip } from "./fish";

interface WorkersAI {
  run: (model: string, input: Record<string, unknown>) => Promise<Record<string, unknown>>;
}

interface RpcRequest {
  jsonrpc: "2.0";
  id?: string | number | null;
  method: string;
  params?: Record<string, unknown>;
}

type ContentBlock =
  | { type: "text"; text: string }
  | { type: "image"; data: string; mimeType: string };

const TOOLS = [
  {
    name: "gpu_status",
    description: "Check Colab GPU online status, active model, and current loading stage.",
    inputSchema: { type: "object", properties: {} },
  },
  {
    name: "activate_model",
    description: "Load or hot-swap the active model on Colab GPU ('zimage', 'anima', or 'tts'). Returns immediately; poll gpu_status until state is 'ready'.",
    inputSchema: {
      type: "object",
      properties: {
        model: { type: "string", enum: ["zimage", "anima", "tts"], description: "Model ID to activate" },
      },
      required: ["model"],
    },
  },
  {
    name: "list_loras",
    description: "List available LoRA files (.safetensors) and their trigger words from Google Drive for 'zimage' or 'anima'.",
    inputSchema: {
      type: "object",
      properties: {
        model: { type: "string", enum: ["zimage", "anima"], default: "zimage", description: "Image model ID whose LoRA folder to scan" },
      },
    },
  },
  {
    name: "generate_image",
    description: "Generate an image with Z-Image-Turbo ('zimage', default 9 steps) or Anima Base v1.0 ('anima', default 30 steps, CFG 4.5, supports negative_prompt). Requires the chosen model to be active and ready.",
    inputSchema: {
      type: "object",
      properties: {
        model: { type: "string", enum: ["zimage", "anima"], default: "zimage", description: "Image model ID to use" },
        prompt: { type: "string", description: "Image generation prompt" },
        negative_prompt: { type: "string", description: "Optional negative prompt (used by 'anima'; omitted uses Anima default)" },
        width: { type: "integer", description: "Image width (default 576 for zimage, 768 for anima)" },
        height: { type: "integer", default: 1024 },
        steps: { type: "integer", description: "Inference steps (default 9 for zimage, 30 for anima)" },
        guidance_scale: { type: "number", description: "CFG scale for 'anima' (default 4.5)" },
        seed: { type: "integer", description: "Optional random seed" },
        lora: { type: "string", description: "Optional LoRA gdrive_uri from list_loras" },
        lora_scale: { type: "number", default: 0.8 },
        include_image: {
          type: "boolean",
          default: false,
          description: "Include a 256px WebP thumbnail as an inline base64 image block for visual inspection",
        },
      },
      required: ["prompt"],
    },
  },
  {
    name: "generate_tts",
    description:
      "Synthesize speech with Breeze-TTS-2. Supports optional voice cloning via ref_audio_url or ref_audio_b64 (5-15s clean speech recommended). If ref_text is omitted when cloning, it is auto-transcribed with Workers AI. Requires 'tts' to be active and ready.",
    inputSchema: {
      type: "object",
      properties: {
        text: { type: "string", description: "Text to synthesize" },
        instruction: { type: "string", description: "Optional speaking style instruction" },
        cfg_scale: { type: "number", description: "Optional CFG scale (1.0 - 6.0; only applies when instruction is provided)" },
        seed: { type: "integer", description: "Optional random seed" },
        ref_audio_url: { type: "string", description: "Optional reference audio URL for voice cloning (supports previous audio_url or external HTTP(S) audio URL)" },
        ref_audio_b64: { type: "string", description: "Optional base64-encoded reference audio (or data:audio/...;base64,... URI) for voice cloning" },
        ref_audio_ext: { type: "string", description: "Optional reference audio extension (e.g. .wav, .mp3, .m4a); auto-detected if omitted" },
        ref_text: { type: "string", description: "Optional verbatim transcript of the reference audio; auto-transcribed via Workers AI if omitted" },
      },
      required: ["text"],
    },
  },
  {
    name: "list_fish_voices",
    description: "List available Chinese female and private Fish Audio voice models (returns reference_id, title, and tags).",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string", description: "Optional keyword to filter voice titles" },
      },
    },
  },
  {
    name: "fish_tts",
    description:
      "Synthesize expressive speech via Fish Audio cloud API without touching Colab GPU VRAM. Defaults to 's3-pro-free' and saved voice ID. Supports square-bracket emotion tags like [sigh], [chuckle], [whisper], [laughing]. Returns a downloadable audio_url.",
    inputSchema: {
      type: "object",
      properties: {
        text: { type: "string", description: "Speech text, optionally including s3-pro emotion cues like [sigh] or [chuckle]" },
        reference_id: { type: "string", description: "Optional Fish Audio voice model ID from list_fish_voices (uses saved default if omitted)" },
        model: { type: "string", default: "s3-pro-free", description: "Fish Audio TTS model header (e.g. 's3-pro-free', 's3-pro', 's2.1-pro-free')" },
        format: { type: "string", enum: ["mp3", "wav", "opus"], default: "mp3", description: "Audio format" },
      },
      required: ["text"],
    },
  },
];

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

function toBase64(buf: ArrayBuffer): string {
  const bytes = new Uint8Array(buf);
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(bin);
}

async function getGpuRow(db: D1Database) {
  return db
    .prepare(`SELECT url, meta, updated_at FROM tunnels WHERE id = 'gpu'`)
    .first<{ url: string; meta: string; updated_at: number }>();
}

async function fetchFromUrl(url: string, token: string, path: string, init?: RequestInit): Promise<Response> {
  const headers = new Headers(init?.headers);
  if (token) headers.set("X-Hub-Secret", token);
  const resp = await fetch(url + path, { ...init, headers });
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    try {
      const data = (await resp.json()) as { error?: string };
      if (data.error) msg = data.error;
    } catch {}
    throw new Error(msg);
  }
  return resp;
}

async function gpuFetch(db: D1Database, token: string, path: string, init?: RequestInit): Promise<Response> {
  const row = await getGpuRow(db);
  if (!row || Date.now() - Number(row.updated_at) >= 90_000) {
    throw new Error("GPU offline");
  }
  return fetchFromUrl(row.url, token, path, init);
}

const POLL_DELAYS_MS = [2000, 3000, 4000, 5000];

async function runGpuTask(
  db: D1Database,
  token: string,
  tasksPath: string,
  body: Record<string, unknown>
): Promise<Record<string, unknown>> {
  const row = await getGpuRow(db);
  if (!row || Date.now() - Number(row.updated_at) >= 90_000) {
    throw new Error("GPU offline");
  }

  const created = (await (
    await fetchFromUrl(row.url, token, tasksPath, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    })
  ).json()) as { task_id: string };

  const deadline = Date.now() + 180_000;
  let attempt = 0;
  while (Date.now() < deadline) {
    const delay = POLL_DELAYS_MS[Math.min(attempt++, POLL_DELAYS_MS.length - 1)];
    await sleep(delay);
    const st = (await (await fetchFromUrl(row.url, token, `${tasksPath}/${created.task_id}`)).json()) as {
      status: string;
      result?: Record<string, unknown>;
      error?: string;
    };
    if (st.status === "completed" && st.result) return st.result;
    if (st.status === "failed") throw new Error(st.error || "Task failed");
  }
  throw new Error("Task timed out");
}

function mediaUrl(origin: string, path: string, token: string): string {
  const q = token ? `?token=${encodeURIComponent(token)}` : "";
  return `${origin}${path}${q}`;
}

function extFromMimeOrPath(mime?: string | null, path?: string | null): string {
  const m = (mime || "").toLowerCase().split(";")[0].trim();
  const mimeMap: Record<string, string> = {
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/webm": ".webm",
  };
  if (mimeMap[m]) return mimeMap[m];
  if (path) {
    const clean = path.split("?")[0];
    const match = clean.match(/\.(wav|mp3|m4a|aac|ogg|flac|mp4|webm|opus)$/i);
    if (match) return `.${match[1].toLowerCase()}`;
  }
  return ".wav";
}

async function resolveRefAudio(
  args: Record<string, unknown>,
  db: D1Database,
  origin: string,
  token: string,
  ai?: WorkersAI
): Promise<{ ref_audio_b64: string; ref_audio_ext: string; ref_text: string } | null> {
  const rawUrl = typeof args.ref_audio_url === "string" ? args.ref_audio_url.trim() : "";
  const rawB64 = typeof args.ref_audio_b64 === "string" ? args.ref_audio_b64.trim() : "";
  if (!rawUrl && !rawB64) return null;

  let b64 = "";
  let ext = typeof args.ref_audio_ext === "string" ? args.ref_audio_ext.trim().toLowerCase() : "";
  if (ext && !ext.startsWith(".")) ext = `.${ext}`;

  if (rawB64) {
    const dataMatch = rawB64.match(/^data:([^;]+);base64,(.+)$/i);
    if (dataMatch) {
      if (!ext) ext = extFromMimeOrPath(dataMatch[1], null);
      b64 = dataMatch[2].trim();
    } else {
      b64 = rawB64;
    }
    if (!ext) ext = ".wav";
  } else if (rawUrl) {
    let resp: Response;
    let parsed: URL;
    try {
      parsed = new URL(rawUrl);
    } catch {
      throw new Error("Invalid ref_audio_url");
    }
    if (parsed.origin === origin && parsed.pathname.startsWith("/api/gpu/")) {
      resp = await gpuFetch(db, token, parsed.pathname.slice(8) + parsed.search);
    } else if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      resp = await fetch(rawUrl);
      if (!resp.ok) throw new Error(`Failed to fetch ref_audio_url (HTTP ${resp.status})`);
    } else {
      throw new Error("ref_audio_url must be http:// or https://");
    }
    const buf = await resp.arrayBuffer();
    if (!buf.byteLength) throw new Error("Reference audio is empty");
    if (buf.byteLength > 15 * 1024 * 1024) throw new Error("Reference audio exceeds 15MB limit");
    b64 = toBase64(buf);
    if (!ext) ext = extFromMimeOrPath(resp.headers.get("Content-Type"), parsed.pathname);
  }

  let refText = typeof args.ref_text === "string" ? args.ref_text.trim() : "";
  if (!refText) {
    if (!ai) throw new Error("ref_text is required when Workers AI binding is not configured");
    const tr = await ai.run("@cf/openai/whisper-large-v3-turbo", { audio: b64, task: "transcribe" });
    refText = String(tr?.text || "").trim();
    if (!refText) throw new Error("Auto-transcription returned empty text; please provide ref_text explicitly");
  }

  return { ref_audio_b64: b64, ref_audio_ext: ext, ref_text: refText };
}

async function callTool(
  name: string,
  args: Record<string, unknown>,
  db: D1Database,
  origin: string,
  token: string,
  ai?: WorkersAI,
  fishApiKey?: string
): Promise<ContentBlock[]> {
  if (name === "gpu_status") {
    const row = await getGpuRow(db);
    const online = Boolean(row && Date.now() - Number(row.updated_at) < 90_000);
    const data = row
      ? { online, meta: JSON.parse(row.meta || "{}"), updated_at: row.updated_at }
      : { online: false, meta: {} };
    return [{ type: "text", text: JSON.stringify(data, null, 2) }];
  }

  if (name === "activate_model") {
    const resp = await gpuFetch(db, token, "/models/activate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model: args.model }),
    });
    return [{ type: "text", text: JSON.stringify(await resp.json(), null, 2) }];
  }

  if (name === "list_loras") {
    const model = args.model === "anima" ? "anima" : "zimage";
    const resp = await gpuFetch(db, token, `/m/${model}/loras`);
    return [{ type: "text", text: JSON.stringify(await resp.json(), null, 2) }];
  }

  if (name === "generate_image") {
    const model = args.model === "anima" ? "anima" : "zimage";
    const isAnima = model === "anima";
    const payload: Record<string, unknown> = {
      prompt: args.prompt,
      width: args.width ?? (isAnima ? 768 : 576),
      height: args.height ?? 1024,
      steps: args.steps ?? (isAnima ? 30 : 9),
      seed: args.seed ?? null,
      lora: args.lora ?? null,
      lora_scale: args.lora_scale ?? 0.8,
    };
    if (isAnima) {
      if (args.negative_prompt !== undefined) payload.negative_prompt = args.negative_prompt;
      if (args.guidance_scale !== undefined) payload.guidance_scale = args.guidance_scale;
    }
    const res = await runGpuTask(db, token, `/m/${model}/tasks`, payload);
    const out: Record<string, unknown> = {
      model,
      image_url: mediaUrl(origin, String(res.image_path), token),
      thumb_url: mediaUrl(origin, String(res.thumb_path), token),
      prompt: res.prompt,
      width: res.width,
      height: res.height,
      steps: res.steps,
      seed: res.seed,
      lora: res.lora,
      lora_scale: res.lora_scale,
      gpu_elapsed_s: res.gpu_elapsed_s,
    };
    if (isAnima) {
      out.negative_prompt = res.negative_prompt;
      out.guidance_scale = res.guidance_scale;
    }
    const blocks: ContentBlock[] = [{ type: "text", text: JSON.stringify(out, null, 2) }];
    if (args.include_image && typeof res.thumb_path === "string") {
      const thumbResp = await gpuFetch(db, token, res.thumb_path.replace(/^\/api\/gpu/, ""));
      blocks.push({ type: "image", data: toBase64(await thumbResp.arrayBuffer()), mimeType: "image/webp" });
    }
    return blocks;
  }

  if (name === "generate_tts") {
    const inst = typeof args.instruction === "string" ? args.instruction.trim() || null : null;
    const ref = await resolveRefAudio(args, db, origin, token, ai);
    const cfgScale = inst ? (args.cfg_scale ?? 4.0) : 1.0;
    const res = await runGpuTask(db, token, "/m/tts/tasks", {
      text: args.text,
      instruction: inst,
      cfg_scale: cfgScale,
      seed: args.seed ?? null,
      ...(ref ? ref : {}),
    });
    const out: Record<string, unknown> = {
      audio_url: mediaUrl(origin, String(res.audio_path), token),
      text: res.text,
      instruction: res.instruction,
      cloned: Boolean(res.cloned),
      cfg_scale: res.cfg_scale,
      seed: res.seed,
      duration_s: res.duration_s,
      gpu_elapsed_s: res.gpu_elapsed_s,
    };
    if (ref) out.ref_text = ref.ref_text;
    return [{ type: "text", text: JSON.stringify(out, null, 2) }];
  }

  if (name === "list_fish_voices") {
    const query = typeof args.query === "string" ? args.query : "";
    const voices = await listFishVoices(db, fishApiKey, query);
    return [{ type: "text", text: JSON.stringify({ voices, count: voices.length }, null, 2) }];
  }

  if (name === "fish_tts") {
    const clip = await synthesizeAndStoreFishClip(db, fishApiKey, {
      text: String(args.text || ""),
      reference_id: typeof args.reference_id === "string" ? args.reference_id : undefined,
      model: typeof args.model === "string" ? args.model : undefined,
      format: typeof args.format === "string" ? args.format : undefined,
    });
    const out = {
      id: clip.id,
      audio_url: mediaUrl(origin, `/api/fish/clips/${clip.id}.${clip.ext}`, token),
      bytes: clip.bytes,
      model: clip.model,
      reference_id: clip.reference_id,
      text: clip.text,
    };
    return [{ type: "text", text: JSON.stringify(out, null, 2) }];
  }

  throw new Error(`Unknown tool: ${name}`);
}

export async function handleMcp(
  req: Request,
  db: D1Database,
  origin: string,
  token: string,
  cors: Record<string, string>,
  ai?: WorkersAI,
  fishApiKey?: string
): Promise<Response> {
  const reply = (data: unknown, status = 200) =>
    new Response(JSON.stringify(data), {
      status,
      headers: { "Content-Type": "application/json; charset=utf-8", ...cors },
    });

  if (req.method !== "POST") return reply({ error: "Method not allowed" }, 405);

  let rpc: RpcRequest;
  try {
    rpc = (await req.json()) as RpcRequest;
  } catch {
    return reply({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } }, 400);
  }

  if (rpc.id === undefined || rpc.method.startsWith("notifications/")) {
    return new Response(null, { status: 202, headers: cors });
  }

  const ok = (result: unknown) => reply({ jsonrpc: "2.0", id: rpc.id, result });
  const err = (code: number, message: string) => reply({ jsonrpc: "2.0", id: rpc.id, error: { code, message } });

  if (rpc.method === "initialize") {
    return ok({
      protocolVersion: "2025-03-26",
      capabilities: { tools: {} },
      serverInfo: { name: "hybrid-studio", version: "0.1.0" },
    });
  }
  if (rpc.method === "ping") return ok({});
  if (rpc.method === "tools/list") return ok({ tools: TOOLS });

  if (rpc.method === "tools/call") {
    const name = String(rpc.params?.name || "");
    const args = (rpc.params?.arguments as Record<string, unknown>) || {};
    try {
      const content = await callTool(name, args, db, origin, token, ai, fishApiKey);
      return ok({ content });
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      return ok({ content: [{ type: "text", text: msg }], isError: true });
    }
  }

  return err(-32601, `Method not found: ${rpc.method}`);
}
