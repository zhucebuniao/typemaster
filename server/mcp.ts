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
    description: "Load or hot-swap the active model on Colab GPU ('zimage' or 'tts'). Returns immediately; poll gpu_status until state is 'ready'.",
    inputSchema: {
      type: "object",
      properties: {
        model: { type: "string", enum: ["zimage", "tts"], description: "Model ID to activate" },
      },
      required: ["model"],
    },
  },
  {
    name: "list_loras",
    description: "List available Z-Image-Turbo LoRA files (.safetensors) and their trigger words from Google Drive.",
    inputSchema: { type: "object", properties: {} },
  },
  {
    name: "generate_image",
    description: "Generate an image with Z-Image-Turbo. Requires 'zimage' to be active and ready.",
    inputSchema: {
      type: "object",
      properties: {
        prompt: { type: "string", description: "Image generation prompt" },
        width: { type: "integer", default: 576 },
        height: { type: "integer", default: 1024 },
        steps: { type: "integer", default: 9 },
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
    description: "Synthesize speech with Breeze-TTS-2. Requires 'tts' to be active and ready.",
    inputSchema: {
      type: "object",
      properties: {
        text: { type: "string", description: "Text to synthesize" },
        instruction: { type: "string", description: "Optional speaking style instruction" },
        cfg_scale: { type: "number", description: "Optional CFG scale (1.0 - 6.0)" },
        seed: { type: "integer", description: "Optional random seed" },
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

async function callTool(
  name: string,
  args: Record<string, unknown>,
  db: D1Database,
  origin: string,
  token: string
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
    const resp = await gpuFetch(db, token, "/m/zimage/loras");
    return [{ type: "text", text: JSON.stringify(await resp.json(), null, 2) }];
  }

  if (name === "generate_image") {
    const res = await runGpuTask(db, token, "/m/zimage/tasks", {
      prompt: args.prompt,
      width: args.width ?? 576,
      height: args.height ?? 1024,
      steps: args.steps ?? 9,
      seed: args.seed ?? null,
      lora: args.lora ?? null,
      lora_scale: args.lora_scale ?? 0.8,
    });
    const out = {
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
    const blocks: ContentBlock[] = [{ type: "text", text: JSON.stringify(out, null, 2) }];
    if (args.include_image && typeof res.thumb_path === "string") {
      const thumbResp = await gpuFetch(db, token, res.thumb_path.replace(/^\/api\/gpu/, ""));
      blocks.push({ type: "image", data: toBase64(await thumbResp.arrayBuffer()), mimeType: "image/webp" });
    }
    return blocks;
  }

  if (name === "generate_tts") {
    const res = await runGpuTask(db, token, "/m/tts/tasks", {
      text: args.text,
      instruction: args.instruction ?? null,
      cfg_scale: args.cfg_scale ?? null,
      seed: args.seed ?? null,
    });
    const out = {
      audio_url: mediaUrl(origin, String(res.audio_path), token),
      text: res.text,
      instruction: res.instruction,
      cfg_scale: res.cfg_scale,
      seed: res.seed,
      duration_s: res.duration_s,
      gpu_elapsed_s: res.gpu_elapsed_s,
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
  cors: Record<string, string>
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
      const content = await callTool(name, args, db, origin, token);
      return ok({ content });
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      return ok({ content: [{ type: "text", text: msg }], isError: true });
    }
  }

  return err(-32601, `Method not found: ${rpc.method}`);
}
