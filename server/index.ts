import { env } from "cloudflare:workers";
import { serveFishClip } from "./fish";
import { handleMcp } from "./mcp";

interface HubEnv {
  DB: D1Database;
  AI?: { run: (model: string, input: Record<string, unknown>) => Promise<Record<string, unknown>> };
  API_TOKEN?: string;
  FISH_API_KEY?: string;
}

const CORS: Record<string, string> = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET,POST,DELETE,OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type,Authorization,Range,Mcp-Session-Id",
};

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", ...CORS },
  });

let schemaReady = false;
async function ensureSchema(db: D1Database) {
  if (schemaReady) return;
  await db.batch([
    db.prepare(
      `CREATE TABLE IF NOT EXISTS tunnels (id TEXT PRIMARY KEY, url TEXT NOT NULL, meta TEXT NOT NULL DEFAULT '{}', updated_at INTEGER NOT NULL)`
    ),
    db.prepare(
      `CREATE TABLE IF NOT EXISTS kv_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL)`
    ),
    db.prepare(
      `CREATE TABLE IF NOT EXISTS fish_clips (id TEXT PRIMARY KEY, mime TEXT NOT NULL, data_b64 TEXT NOT NULL, text TEXT NOT NULL, created_at INTEGER NOT NULL)`
    ),
  ]);
  schemaReady = true;
}

const enc = new TextEncoder();
async function safeEqual(a: string, b: string): Promise<boolean> {
  if (!a || !b) return false;
  const [ha, hb] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(a)),
    crypto.subtle.digest("SHA-256", enc.encode(b)),
  ]);
  return crypto.subtle.timingSafeEqual(ha, hb);
}

async function authorized(req: Request, url: URL, token: string): Promise<boolean> {
  if (!token) return true;
  const auth = req.headers.get("Authorization") || "";
  const bearer = auth.startsWith("Bearer ") ? auth.slice(7).trim() : "";
  const candidate = bearer || url.searchParams.get("token") || "";
  return safeEqual(candidate, token);
}

async function proxyGpu(
  db: D1Database,
  subPath: string,
  req: Request,
  url: URL,
  token: string
): Promise<Response> {
  const row = await db
    .prepare(`SELECT url, updated_at FROM tunnels WHERE id = 'gpu'`)
    .first<{ url: string; updated_at: number }>();
  if (!row || Date.now() - Number(row.updated_at) >= 90_000) {
    return json({ error: "GPU offline" }, 503);
  }

  const upstream = new URL(row.url + subPath);
  url.searchParams.forEach((v, k) => k !== "token" && upstream.searchParams.set(k, v));

  const fwd = new Headers();
  for (const h of ["Content-Type", "Range", "Accept"]) {
    const v = req.headers.get(h);
    if (v) fwd.set(h, v);
  }
  if (token) fwd.set("X-Hub-Secret", token);

  try {
    const resp = await fetch(upstream.toString(), {
      method: req.method,
      headers: fwd,
      body: req.method === "GET" || req.method === "HEAD" ? undefined : req.body,
    });
    const hdrs = new Headers(CORS);
    for (const h of ["Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Content-Disposition", "Cache-Control"]) {
      const v = resp.headers.get(h);
      if (v) hdrs.set(h, v);
    }
    return new Response(resp.body, { status: resp.status, headers: hdrs });
  } catch (err) {
    console.error(`[hub] proxy error path=${subPath}:`, err);
    return json({ error: "GPU unreachable" }, 502);
  }
}

export default {
  async fetch(req: Request): Promise<Response> {
    if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });

    const hubEnv = env as unknown as HubEnv;
    const { DB, AI, API_TOKEN } = hubEnv;
    const token = (API_TOKEN || "").trim();
    const url = new URL(req.url);
    const { pathname: p } = url;

    if (p === "/api/health" && req.method === "GET") {
      return json({ ok: true, time: Date.now(), auth_required: Boolean(token) });
    }
    if (!(await authorized(req, url, token))) return json({ error: "Unauthorized" }, 401);

    await ensureSchema(DB);

    if (p === "/mcp") {
      return handleMcp(req, DB, url.origin, token, CORS, AI, hubEnv.FISH_API_KEY);
    }

    if (p.startsWith("/api/fish/clips/") && req.method === "GET") {
      return serveFishClip(DB, p.slice("/api/fish/clips/".length), CORS);
    }

    if (p === "/api/tunnel") {
      if (req.method === "POST") {
        const b = (await req.json()) as { id?: string; url?: string; meta?: Record<string, unknown> };
        const id = b.id || "gpu";
        const target = (b.url || "").trim().replace(/\/+$/, "");
        if (!target.startsWith("https://")) return json({ error: "Invalid https:// url" }, 400);
        const now = Date.now();
        await DB.prepare(
          `INSERT INTO tunnels (id, url, meta, updated_at) VALUES (?1, ?2, ?3, ?4)
           ON CONFLICT(id) DO UPDATE SET url=excluded.url, meta=excluded.meta, updated_at=excluded.updated_at`
        ).bind(id, target, JSON.stringify(b.meta || {}), now).run();
        return json({ ok: true, id, updated_at: now });
      }
      if (req.method === "GET") {
        const { results } = await DB.prepare(`SELECT id, meta, updated_at FROM tunnels`).all<{ id: string; meta: string; updated_at: number }>();
        const now = Date.now();
        const services: Record<string, { online: boolean; meta: Record<string, unknown>; updated_at: number }> = {};
        for (const r of results) {
          services[r.id] = { online: now - Number(r.updated_at) < 90_000, meta: JSON.parse(r.meta || "{}"), updated_at: r.updated_at };
        }
        return json({ services });
      }
    }

    if (p === "/api/transcribe" && req.method === "POST") {
      if (!AI) return json({ error: "Workers AI binding not configured" }, 503);
      try {
        const b = (await req.json()) as { audio?: string; language?: string };
        const audio = (b.audio || "").trim();
        if (!audio) return json({ error: "audio is required" }, 400);
        const input: Record<string, unknown> = { audio, task: "transcribe" };
        if (b.language) input.language = b.language;
        const res = await AI.run("@cf/openai/whisper-large-v3-turbo", input);
        const info = (res?.transcription_info || {}) as { language?: string };
        return json({ text: String(res?.text || "").trim(), language: info.language || null });
      } catch (err) {
        console.error("[hub] transcribe error:", err);
        return json({ error: err instanceof Error ? err.message : "Transcribe failed" }, 502);
      }
    }

    if (p.startsWith("/api/gpu/")) {
      return proxyGpu(DB, p.slice(8) || "/", req, url, token);
    }

    return json({ error: "Not found" }, 404);
  },
} satisfies ExportedHandler;
