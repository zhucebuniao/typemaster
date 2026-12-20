import { env } from "cloudflare:workers";

interface HubEnv {
  DB: D1Database;
  API_TOKEN?: string;
}

const CORS: Record<string, string> = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET,POST,DELETE,OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type,Authorization,Range",
};

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", ...CORS },
  });

const parseJson = <T>(raw: unknown, fallback: T): T => {
  if (typeof raw !== "string" || !raw) return fallback;
  try {
    return JSON.parse(raw) as T;
  } catch {
    return fallback;
  }
};

let schemaReady = false;
async function ensureSchema(db: D1Database) {
  if (schemaReady) return;
  await db.prepare(
    `CREATE TABLE IF NOT EXISTS tunnels (id TEXT PRIMARY KEY, url TEXT NOT NULL, meta TEXT NOT NULL DEFAULT '{}', updated_at INTEGER NOT NULL)`
  ).run();
  schemaReady = true;
}

function authorized(req: Request, url: URL, token: string): boolean {
  if (!token) return true;
  const auth = req.headers.get("Authorization") || "";
  const bearer = auth.startsWith("Bearer ") ? auth.slice(7).trim() : "";
  return bearer === token || (url.searchParams.get("token") || "") === token;
}

async function proxyTunnel(
  db: D1Database,
  serviceId: string,
  subPath: string,
  req: Request,
  url: URL,
  token: string
): Promise<Response> {
  const row = await db
    .prepare(`SELECT url, updated_at FROM tunnels WHERE id = ?1`)
    .bind(serviceId)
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
    if (resp.status === 530) {
      if (Date.now() - Number(row.updated_at) >= 25_000) {
        await db.prepare(`DELETE FROM tunnels WHERE id = ?1`).bind(serviceId).run();
      }
      return json({ error: "GPU warming up" }, 503);
    }
    const hdrs = new Headers(CORS);
    for (const h of ["Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Content-Disposition", "Cache-Control"]) {
      const v = resp.headers.get(h);
      if (v) hdrs.set(h, v);
    }
    return new Response(resp.body, { status: resp.status, headers: hdrs });
  } catch (err) {
    console.error(`[hub] proxy error service=${serviceId} path=${subPath}:`, err);
    return json({ error: "GPU unreachable" }, 502);
  }
}

export default {
  async fetch(req: Request): Promise<Response> {
    if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });

    const { DB, API_TOKEN } = env as unknown as HubEnv;
    const token = (API_TOKEN || "").trim();
    const url = new URL(req.url);
    const { pathname: p } = url;

    if (p === "/api/health" && req.method === "GET") {
      return json({ ok: true, time: Date.now(), auth_required: Boolean(token) });
    }
    if (!authorized(req, url, token)) return json({ error: "Unauthorized" }, 401);

    await ensureSchema(DB);

    if (p === "/api/tunnel") {
      if (req.method === "POST") {
        const b = (await req.json()) as { id?: string; url?: string; meta?: Record<string, unknown> };
        const id = (b.id || "gpu").replace(/[^a-zA-Z0-9_-]/g, "") || "gpu";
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
          services[r.id] = { online: now - Number(r.updated_at) < 90_000, meta: parseJson(r.meta, {}), updated_at: r.updated_at };
        }
        return json({ services });
      }
      if (req.method === "DELETE") {
        const id = (url.searchParams.get("id") || "gpu").trim() || "gpu";
        await DB.prepare(`DELETE FROM tunnels WHERE id = ?1`).bind(id).run();
        return json({ ok: true, id });
      }
    }

    if (p.startsWith("/api/gpu/")) {
      return proxyTunnel(DB, "gpu", p.slice(8) || "/", req, url, token);
    }
    const svcMatch = p.match(/^\/api\/service\/([a-zA-Z0-9_-]+)(\/.*)?$/);
    if (svcMatch) {
      return proxyTunnel(DB, svcMatch[1], svcMatch[2] || "/", req, url, token);
    }

    return json({ error: "Not found" }, 404);
  },
} satisfies ExportedHandler;
