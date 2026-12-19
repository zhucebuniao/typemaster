import { env } from "cloudflare:workers";

interface HubEnv {
  DB: D1Database;
  ARTIFACTS?: R2Bucket;
  API_TOKEN?: string;
}

const CORS_HEADERS: Record<string, string> = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET,POST,PUT,DELETE,OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type,Authorization",
};

let schemaReady = false;

async function ensureSchema(db: D1Database): Promise<void> {
  if (schemaReady) return;
  await db.batch([
    db.prepare(`
      CREATE TABLE IF NOT EXISTS nodes (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,
        capabilities TEXT NOT NULL DEFAULT '[]',
        meta TEXT NOT NULL DEFAULT '{}',
        last_seen_at INTEGER NOT NULL
      )
    `),
    db.prepare(`
      CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY,
        type TEXT NOT NULL,
        target_capability TEXT NOT NULL DEFAULT 'any',
        payload TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'queued',
        worker_id TEXT,
        result TEXT,
        error TEXT,
        artifact_key TEXT,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
      )
    `),
    db.prepare(`
      CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs (status, created_at)
    `),
    db.prepare(`
      CREATE TABLE IF NOT EXISTS files (
        key TEXT PRIMARY KEY,
        content_type TEXT NOT NULL,
        data BLOB NOT NULL,
        created_at INTEGER NOT NULL
      )
    `),
    db.prepare(`
      CREATE TABLE IF NOT EXISTS tunnels (
        id TEXT PRIMARY KEY,
        url TEXT NOT NULL,
        meta TEXT NOT NULL DEFAULT '{}',
        updated_at INTEGER NOT NULL
      )
    `),
  ]);
  schemaReady = true;
}

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      ...CORS_HEADERS,
    },
  });
}

function parseJsonSafe<T>(raw: string | null | undefined, fallback: T): T {
  if (!raw) return fallback;
  try {
    return JSON.parse(raw) as T;
  } catch {
    return fallback;
  }
}

function checkAuth(request: Request, url: URL, hubEnv: HubEnv): Response | null {
  const expected = (hubEnv.API_TOKEN || "").trim();
  if (!expected) return null;

  const authHeader = request.headers.get("Authorization") || "";
  const bearer = authHeader.startsWith("Bearer ") ? authHeader.slice(7).trim() : "";
  const queryToken = url.searchParams.get("token") || "";

  if (bearer === expected || queryToken === expected) {
    return null;
  }
  return json({ error: "Unauthorized" }, 401);
}

function formatJob(row: Record<string, unknown>) {
  return {
    id: row.id,
    type: row.type,
    target_capability: row.target_capability,
    payload: parseJsonSafe(row.payload as string, {}),
    status: row.status,
    worker_id: row.worker_id ?? null,
    result: parseJsonSafe(row.result as string | null, null),
    error: row.error ?? null,
    artifact_key: row.artifact_key ?? null,
    created_at: row.created_at,
    updated_at: row.updated_at,
  };
}

export default {
  async fetch(request: Request): Promise<Response> {
    const hubEnv = env as unknown as HubEnv;
    const url = new URL(request.url);
    const { pathname } = url;

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }

    if (pathname === "/api/health" && request.method === "GET") {
      return json({
        ok: true,
        time: Date.now(),
        auth_required: Boolean((hubEnv.API_TOKEN || "").trim()),
      });
    }

    const authErr = checkAuth(request, url, hubEnv);
    if (authErr) return authErr;

    await ensureSchema(hubEnv.DB);

    // ─── Multi-Service Colab Tunnel Registration & Direct Proxy ───
    if (pathname === "/api/tunnel" && request.method === "POST") {
      const body = (await request.json()) as {
        id?: string;
        url?: string;
        meta?: Record<string, unknown>;
      };
      const serviceId = (body.id || "colab").trim().replace(/[^a-zA-Z0-9_-]/g, "") || "colab";
      const targetUrl = (body.url || "").trim().replace(/\/+$/, "");
      if (!targetUrl.startsWith("https://")) {
        return json({ error: "Valid https:// tunnel url is required" }, 400);
      }
      const now = Date.now();
      await hubEnv.DB.prepare(
        `INSERT INTO tunnels (id, url, meta, updated_at)
         VALUES (?1, ?2, ?3, ?4)
         ON CONFLICT(id) DO UPDATE SET
           url = excluded.url,
           meta = excluded.meta,
           updated_at = excluded.updated_at`
      )
        .bind(serviceId, targetUrl, JSON.stringify(body.meta || {}), now)
        .run();
      return json({ ok: true, id: serviceId, updated_at: now });
    }

    if (pathname === "/api/tunnel" && request.method === "GET") {
      const { results } = await hubEnv.DB.prepare(
        `SELECT id, url, meta, updated_at FROM tunnels`
      ).all<{ id: string; url: string; meta: string; updated_at: number }>();
      const now = Date.now();
      const services: Record<string, { online: boolean; meta: Record<string, unknown>; updated_at: number }> = {};
      for (const row of results) {
        services[row.id] = {
          online: now - Number(row.updated_at) < 120_000,
          meta: parseJsonSafe<Record<string, unknown>>(row.meta, {}),
          updated_at: row.updated_at,
        };
      }
      const primary = services.colab || null;
      return json({
        online: primary ? primary.online : false,
        meta: primary ? primary.meta : null,
        updated_at: primary ? primary.updated_at : null,
        services,
      });
    }

    if (pathname === "/api/tunnel" && request.method === "DELETE") {
      const serviceId = (url.searchParams.get("id") || "colab").trim() || "colab";
      await hubEnv.DB.prepare(`DELETE FROM tunnels WHERE id = ?1`).bind(serviceId).run();
      return json({ ok: true, id: serviceId });
    }

    const serviceMatch = pathname.match(/^\/api\/service\/([a-zA-Z0-9_-]+)(\/.*)?$/);
    if (serviceMatch || pathname.startsWith("/api/colab/")) {
      const serviceId = serviceMatch ? serviceMatch[1] : "colab";
      const subPath = serviceMatch
        ? serviceMatch[2] || "/"
        : pathname.slice("/api/colab".length) || "/";

      const row = await hubEnv.DB.prepare(
        `SELECT url, updated_at FROM tunnels WHERE id = ?1`
      )
        .bind(serviceId)
        .first<{ url: string; updated_at: number }>();
      if (!row || Date.now() - Number(row.updated_at) >= 120_000) {
        return json({ error: `Service '${serviceId}' tunnel is offline` }, 503);
      }

      const upstreamUrl = new URL(row.url + subPath);
      url.searchParams.forEach((v, k) => {
        if (k !== "token") upstreamUrl.searchParams.set(k, v);
      });

      const fwdHeaders = new Headers();
      for (const h of ["Content-Type", "Range", "Accept"]) {
        const val = request.headers.get(h);
        if (val) fwdHeaders.set(h, val);
      }
      if (hubEnv.API_TOKEN) fwdHeaders.set("X-Hub-Secret", hubEnv.API_TOKEN.trim());

      try {
        const upstreamResp = await fetch(upstreamUrl.toString(), {
          method: request.method,
          headers: fwdHeaders,
          body:
            request.method === "GET" || request.method === "HEAD"
              ? undefined
              : request.body,
        });
        const respHeaders = new Headers(CORS_HEADERS);
        for (const h of [
          "Content-Type",
          "Content-Length",
          "Content-Range",
          "Accept-Ranges",
          "Content-Disposition",
          "Cache-Control",
        ]) {
          const val = upstreamResp.headers.get(h);
          if (val) respHeaders.set(h, val);
        }
        return new Response(upstreamResp.body, {
          status: upstreamResp.status,
          headers: respHeaders,
        });
      } catch (err) {
        return json(
          {
            error: `Failed to reach '${serviceId}' tunnel`,
            detail: err instanceof Error ? err.message : String(err),
          },
          502
        );
      }
    }

    // ─── Nodes ───
    if (pathname === "/api/nodes/heartbeat" && request.method === "POST") {
      const body = (await request.json()) as {
        id?: string;
        name?: string;
        kind?: string;
        capabilities?: string[];
        meta?: Record<string, unknown>;
      };
      if (!body.id || !body.name) {
        return json({ error: "id and name are required" }, 400);
      }
      const now = Date.now();
      await hubEnv.DB.prepare(
        `INSERT INTO nodes (id, name, kind, capabilities, meta, last_seen_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6)
         ON CONFLICT(id) DO UPDATE SET
           name = excluded.name,
           kind = excluded.kind,
           capabilities = excluded.capabilities,
           meta = excluded.meta,
           last_seen_at = excluded.last_seen_at`
      )
        .bind(
          body.id,
          body.name,
          body.kind || "custom",
          JSON.stringify(body.capabilities || []),
          JSON.stringify(body.meta || {}),
          now
        )
        .run();
      return json({ ok: true, last_seen_at: now });
    }

    if (pathname === "/api/nodes" && request.method === "GET") {
      const { results } = await hubEnv.DB.prepare(
        `SELECT * FROM nodes ORDER BY last_seen_at DESC`
      ).all<Record<string, unknown>>();
      const now = Date.now();
      const nodes = results.map((row) => ({
        id: row.id,
        name: row.name,
        kind: row.kind,
        capabilities: parseJsonSafe<string[]>(row.capabilities as string, []),
        meta: parseJsonSafe<Record<string, unknown>>(row.meta as string, {}),
        last_seen_at: row.last_seen_at,
        online: now - Number(row.last_seen_at) < 30_000,
      }));
      return json({ nodes });
    }

    // ─── Jobs ───
    if (pathname === "/api/jobs" && request.method === "POST") {
      const body = (await request.json()) as {
        type?: string;
        target_capability?: string;
        payload?: Record<string, unknown>;
      };
      if (!body.type) {
        return json({ error: "type is required" }, 400);
      }
      const id = crypto.randomUUID().slice(0, 8);
      const now = Date.now();
      const target = (body.target_capability || "any").trim() || "any";
      await hubEnv.DB.prepare(
        `INSERT INTO jobs (id, type, target_capability, payload, status, created_at, updated_at)
         VALUES (?1, ?2, ?3, ?4, 'queued', ?5, ?5)`
      )
        .bind(id, body.type, target, JSON.stringify(body.payload || {}), now)
        .run();

      const row = await hubEnv.DB.prepare(`SELECT * FROM jobs WHERE id = ?1`)
        .bind(id)
        .first<Record<string, unknown>>();
      return json({ job: row ? formatJob(row) : { id } }, 201);
    }

    if (pathname === "/api/jobs" && request.method === "GET") {
      const { results } = await hubEnv.DB.prepare(
        `SELECT * FROM jobs ORDER BY created_at DESC LIMIT 50`
      ).all<Record<string, unknown>>();
      return json({ jobs: results.map(formatJob) });
    }

    if (pathname === "/api/jobs/claim" && request.method === "POST") {
      const body = (await request.json()) as {
        worker_id?: string;
        capabilities?: string[];
      };
      if (!body.worker_id) {
        return json({ error: "worker_id is required" }, 400);
      }
      const caps = new Set(["any", ...(body.capabilities || [])]);
      const { results } = await hubEnv.DB.prepare(
        `SELECT * FROM jobs WHERE status = 'queued' ORDER BY created_at ASC LIMIT 20`
      ).all<Record<string, unknown>>();

      const candidate = results.find((row) =>
        caps.has(String(row.target_capability || "any"))
      );
      if (!candidate) {
        return json({ job: null });
      }

      const now = Date.now();
      const update = await hubEnv.DB.prepare(
        `UPDATE jobs
         SET status = 'running', worker_id = ?1, updated_at = ?2
         WHERE id = ?3 AND status = 'queued'`
      )
        .bind(body.worker_id, now, candidate.id)
        .run();

      if (!update.meta.changes) {
        return json({ job: null });
      }

      const claimed = await hubEnv.DB.prepare(`SELECT * FROM jobs WHERE id = ?1`)
        .bind(candidate.id)
        .first<Record<string, unknown>>();
      return json({ job: claimed ? formatJob(claimed) : null });
    }

    const progressMatch = pathname.match(/^\/api\/jobs\/([^/]+)\/progress$/);
    if (progressMatch && request.method === "POST") {
      const jobId = progressMatch[1];
      const body = (await request.json()) as { stage?: string };
      const now = Date.now();
      await hubEnv.DB.prepare(
        `UPDATE jobs SET result = ?1, updated_at = ?2 WHERE id = ?3 AND status = 'running'`
      )
        .bind(JSON.stringify({ stage: body.stage || "" }), now, jobId)
        .run();
      return json({ ok: true });
    }

    const completeMatch = pathname.match(/^\/api\/jobs\/([^/]+)\/complete$/);
    if (completeMatch && request.method === "POST") {
      const jobId = completeMatch[1];
      const body = (await request.json()) as {
        status?: "completed" | "failed";
        result?: unknown;
        error?: string;
        artifact_key?: string | null;
      };
      const status = body.status === "failed" ? "failed" : "completed";
      const now = Date.now();
      await hubEnv.DB.prepare(
        `UPDATE jobs
         SET status = ?1, result = ?2, error = ?3, artifact_key = ?4, updated_at = ?5
         WHERE id = ?6`
      )
        .bind(
          status,
          body.result !== undefined ? JSON.stringify(body.result) : null,
          body.error ?? null,
          body.artifact_key ?? null,
          now,
          jobId
        )
        .run();
      return json({ ok: true });
    }

    const jobMatch = pathname.match(/^\/api\/jobs\/([^/]+)$/);
    if (jobMatch && request.method === "GET") {
      const row = await hubEnv.DB.prepare(`SELECT * FROM jobs WHERE id = ?1`)
        .bind(jobMatch[1])
        .first<Record<string, unknown>>();
      if (!row) return json({ error: "Job not found" }, 404);
      return json({ job: formatJob(row) });
    }

    // ─── Artifacts (R2 if bound, otherwise D1 fallback) ───
    if (pathname === "/api/files" && request.method === "POST") {
      const rawName = url.searchParams.get("filename") || "upload.bin";
      const safeName = rawName.replace(/[^a-zA-Z0-9._-]/g, "_").slice(0, 80);
      const key = `${Date.now()}-${crypto.randomUUID().slice(0, 6)}-${safeName}`;
      const contentType =
        request.headers.get("Content-Type") || "application/octet-stream";
      const data = await request.arrayBuffer();
      if (hubEnv.ARTIFACTS) {
        await hubEnv.ARTIFACTS.put(key, data, {
          httpMetadata: { contentType },
        });
      } else {
        if (data.byteLength > 1024 * 1024) {
          return json(
            { error: "File exceeds 1MB D1 fallback limit. Enable R2 for large files." },
            413
          );
        }
        await hubEnv.DB.prepare(
          `INSERT INTO files (key, content_type, data, created_at) VALUES (?1, ?2, ?3, ?4)`
        )
          .bind(key, contentType, new Uint8Array(data), Date.now())
          .run();
      }
      return json(
        {
          key,
          size: data.byteLength,
          content_type: contentType,
          storage: hubEnv.ARTIFACTS ? "r2" : "d1",
        },
        201
      );
    }

    if (pathname.startsWith("/api/files/") && request.method === "GET") {
      const key = decodeURIComponent(pathname.slice("/api/files/".length));
      if (hubEnv.ARTIFACTS) {
        const obj = await hubEnv.ARTIFACTS.get(key);
        if (!obj) return json({ error: "File not found" }, 404);
        const headers = new Headers(CORS_HEADERS);
        obj.writeHttpMetadata(headers);
        headers.set("ETag", obj.httpEtag);
        return new Response(obj.body, { headers });
      }
      const row = await hubEnv.DB.prepare(
        `SELECT content_type, data FROM files WHERE key = ?1`
      )
        .bind(key)
        .first<{ content_type: string; data: number[] | ArrayBuffer | Uint8Array }>();
      if (!row) return json({ error: "File not found" }, 404);
      const bytes =
        row.data instanceof Uint8Array
          ? row.data
          : row.data instanceof ArrayBuffer
            ? new Uint8Array(row.data)
            : new Uint8Array(row.data);
      return new Response(bytes, {
        headers: {
          "Content-Type": row.content_type || "application/octet-stream",
          ...CORS_HEADERS,
        },
      });
    }

    return json({ error: "Not found", path: pathname }, 404);
  },
} satisfies ExportedHandler;
