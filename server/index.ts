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
  await db.batch([
    db.prepare(`CREATE TABLE IF NOT EXISTS nodes (id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, capabilities TEXT NOT NULL DEFAULT '[]', meta TEXT NOT NULL DEFAULT '{}', last_seen_at INTEGER NOT NULL)`),
    db.prepare(`CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, type TEXT NOT NULL, target_capability TEXT NOT NULL DEFAULT 'any', payload TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'queued', worker_id TEXT, result TEXT, error TEXT, artifact_key TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)`),
    db.prepare(`CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs (status, created_at)`),
    db.prepare(`CREATE TABLE IF NOT EXISTS tunnels (id TEXT PRIMARY KEY, url TEXT NOT NULL, meta TEXT NOT NULL DEFAULT '{}', updated_at INTEGER NOT NULL)`),
  ]);
  schemaReady = true;
}

const formatJob = (r: Record<string, unknown>) => ({
  id: r.id,
  type: r.type,
  target_capability: r.target_capability,
  payload: parseJson(r.payload, {}),
  status: r.status,
  worker_id: r.worker_id ?? null,
  result: parseJson(r.result, null),
  error: r.error ?? null,
  artifact_key: r.artifact_key ?? null,
  created_at: r.created_at,
  updated_at: r.updated_at,
});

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
    return json({ error: `Service '${serviceId}' is offline` }, 503);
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

    // ─── Tunnels & Multi-Service Proxy ───
    if (p === "/api/tunnel") {
      if (req.method === "POST") {
        const b = (await req.json()) as { id?: string; url?: string; meta?: Record<string, unknown> };
        const id = (b.id || "colab").replace(/[^a-zA-Z0-9_-]/g, "") || "colab";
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
        const c = services.colab;
        return json({ online: c?.online ?? false, meta: c?.meta ?? null, updated_at: c?.updated_at ?? null, services });
      }
      if (req.method === "DELETE") {
        const id = (url.searchParams.get("id") || "colab").trim() || "colab";
        await DB.prepare(`DELETE FROM tunnels WHERE id = ?1`).bind(id).run();
        return json({ ok: true, id });
      }
    }

    const svcMatch = p.match(/^\/api\/service\/([a-zA-Z0-9_-]+)(\/.*)?$/);
    if (p.startsWith("/api/gpu/")) {
      return proxyTunnel(DB, "gpu", p.slice(8) || "/", req, url, token);
    }
    if (svcMatch || p.startsWith("/api/colab/")) {
      return proxyTunnel(DB, svcMatch ? svcMatch[1] : "colab", svcMatch ? svcMatch[2] || "/" : p.slice(10) || "/", req, url, token);
    }

    // ─── Nodes ───
    if (p === "/api/nodes/heartbeat" && req.method === "POST") {
      const b = (await req.json()) as { id?: string; name?: string; kind?: string; capabilities?: string[]; meta?: Record<string, unknown> };
      if (!b.id || !b.name) return json({ error: "id and name required" }, 400);
      const now = Date.now();
      await DB.prepare(
        `INSERT INTO nodes (id, name, kind, capabilities, meta, last_seen_at) VALUES (?1, ?2, ?3, ?4, ?5, ?6)
         ON CONFLICT(id) DO UPDATE SET name=excluded.name, kind=excluded.kind, capabilities=excluded.capabilities, meta=excluded.meta, last_seen_at=excluded.last_seen_at`
      ).bind(b.id, b.name, b.kind || "custom", JSON.stringify(b.capabilities || []), JSON.stringify(b.meta || {}), now).run();
      return json({ ok: true, last_seen_at: now });
    }

    if (p === "/api/nodes" && req.method === "GET") {
      const { results } = await DB.prepare(`SELECT * FROM nodes ORDER BY last_seen_at DESC`).all<Record<string, unknown>>();
      const now = Date.now();
      return json({
        nodes: results.map((r) => ({
          id: r.id, name: r.name, kind: r.kind,
          capabilities: parseJson<string[]>(r.capabilities, []),
          meta: parseJson<Record<string, unknown>>(r.meta, {}),
          last_seen_at: r.last_seen_at,
          online: now - Number(r.last_seen_at) < 60_000,
        })),
      });
    }

    // ─── Jobs (Mac Remote Power Switch) ───
    if (p === "/api/jobs" && req.method === "POST") {
      const b = (await req.json()) as { type?: string; target_capability?: string; payload?: Record<string, unknown> };
      if (!b.type) return json({ error: "type required" }, 400);
      const id = crypto.randomUUID().slice(0, 8);
      const now = Date.now();
      await DB.prepare(`INSERT INTO jobs (id, type, target_capability, payload, status, created_at, updated_at) VALUES (?1, ?2, ?3, ?4, 'queued', ?5, ?5)`)
        .bind(id, b.type, (b.target_capability || "any").trim() || "any", JSON.stringify(b.payload || {}), now).run();
      const row = await DB.prepare(`SELECT * FROM jobs WHERE id = ?1`).bind(id).first<Record<string, unknown>>();
      return json({ job: row ? formatJob(row) : { id } }, 201);
    }

    if (p === "/api/jobs" && req.method === "GET") {
      const { results } = await DB.prepare(`SELECT * FROM jobs ORDER BY created_at DESC LIMIT 30`).all<Record<string, unknown>>();
      return json({ jobs: results.map(formatJob) });
    }

    if (p === "/api/jobs/claim" && req.method === "POST") {
      const b = (await req.json()) as { worker_id?: string; capabilities?: string[] };
      if (!b.worker_id) return json({ error: "worker_id required" }, 400);
      const caps = new Set(["any", ...(b.capabilities || [])]);
      const { results } = await DB.prepare(`SELECT * FROM jobs WHERE status = 'queued' ORDER BY created_at ASC LIMIT 20`).all<Record<string, unknown>>();
      const cand = results.find((r) => caps.has(String(r.target_capability || "any")));
      if (!cand) return json({ job: null });
      const upd = await DB.prepare(`UPDATE jobs SET status='running', worker_id=?1, updated_at=?2 WHERE id=?3 AND status='queued'`)
        .bind(b.worker_id, Date.now(), cand.id).run();
      if (!upd.meta.changes) return json({ job: null });
      const claimed = await DB.prepare(`SELECT * FROM jobs WHERE id = ?1`).bind(cand.id).first<Record<string, unknown>>();
      return json({ job: claimed ? formatJob(claimed) : null });
    }

    const mProg = p.match(/^\/api\/jobs\/([^/]+)\/progress$/);
    if (mProg && req.method === "POST") {
      const b = (await req.json()) as { stage?: string };
      await DB.prepare(`UPDATE jobs SET result=?1, updated_at=?2 WHERE id=?3 AND status='running'`)
        .bind(JSON.stringify({ stage: b.stage || "" }), Date.now(), mProg[1]).run();
      return json({ ok: true });
    }

    const mDone = p.match(/^\/api\/jobs\/([^/]+)\/complete$/);
    if (mDone && req.method === "POST") {
      const b = (await req.json()) as { status?: string; result?: unknown; error?: string };
      await DB.prepare(`UPDATE jobs SET status=?1, result=?2, error=?3, updated_at=?4 WHERE id=?5`)
        .bind(b.status === "failed" ? "failed" : "completed", b.result !== undefined ? JSON.stringify(b.result) : null, b.error ?? null, Date.now(), mDone[1]).run();
      return json({ ok: true });
    }

    const mJob = p.match(/^\/api\/jobs\/([^/]+)$/);
    if (mJob && req.method === "GET") {
      const row = await DB.prepare(`SELECT * FROM jobs WHERE id = ?1`).bind(mJob[1]).first<Record<string, unknown>>();
      return row ? json({ job: formatJob(row) }) : json({ error: "Job not found" }, 404);
    }

    return json({ error: "Not found" }, 404);
  },
} satisfies ExportedHandler;
