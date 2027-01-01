export interface FishEnv {
  DB: D1Database;
  FISH_API_KEY?: string;
}

const DEFAULT_FISH_MODEL = "s3-pro-free";
const CLIP_TTL_MS = 24 * 60 * 60 * 1000;

async function getFishSettings(db: D1Database): Promise<Record<string, string>> {
  const { results } = await db
    .prepare(`SELECT key, value FROM kv_settings WHERE key IN ('fish_api_key', 'fish_voice_id', 'fish_model')`)
    .all<{ key: string; value: string }>();
  const out: Record<string, string> = {};
  for (const r of results) out[r.key] = r.value;
  return out;
}

export async function resolveFishKey(db: D1Database, envKey?: string): Promise<string> {
  const cfg = await getFishSettings(db);
  return (cfg.fish_api_key || envKey || "").trim();
}

export async function listFishVoices(
  db: D1Database,
  envKey?: string,
  query = ""
): Promise<Array<{ id: string; title: string; languages: string[]; tags: string[]; visibility: string }>> {
  const fishKey = await resolveFishKey(db, envKey);
  if (!fishKey) throw new Error("Fish API key not configured");

  type RawVoice = {
    _id?: string;
    title?: string;
    description?: string;
    languages?: string[];
    tags?: string[];
    visibility?: string;
    state?: string;
  };

  const fetchModels = async (params: Record<string, string>): Promise<RawVoice[]> => {
    const u = new URL("https://api.fish.audio/model");
    for (const [k, v] of Object.entries(params)) {
      if (v) u.searchParams.set(k, v);
    }
    const r = await fetch(u.toString(), {
      headers: { Authorization: `Bearer ${fishKey}` },
    });
    if (!r.ok) throw new Error(`Fish Audio HTTP ${r.status}`);
    const d = (await r.json()) as { items?: RawVoice[] };
    return Array.isArray(d.items) ? d.items : [];
  };

  const q = query.trim();
  const [selfItems, femEnItems, femZhItems] = await Promise.all([
    fetchModels({ self: "true", sort_by: "created_at", page_size: "20", ...(q ? { title: q } : {}) }),
    fetchModels({ language: "zh", tag: "female", sort_by: "score", page_size: "36", ...(q ? { title: q } : {}) }),
    fetchModels({ language: "zh", tag: "女", sort_by: "score", page_size: "24", ...(q ? { title: q } : {}) }).catch(
      () => [] as RawVoice[]
    ),
  ]);

  const kanaRe = /[\u3040-\u30ff]/;
  const hanRe = /[\u4e00-\u9fff]/;
  const maleRe = /\b(male|man|boy|gentleman)\b|(男|男声|少年|大叔|青年男|男性|先生|老头|小哥)/i;
  const femaleRe = /\b(female|woman|girl|lady)\b|(女|姐|妹|娘|萝莉|少女|御姐|甜美|温柔|少妇|阿姨)/i;

  const seen = new Set<string>();
  const voices: Array<{ id: string; title: string; languages: string[]; tags: string[]; visibility: string }> = [];

  for (const it of [...selfItems, ...femEnItems, ...femZhItems]) {
    const id = String(it._id || "").trim();
    if (!id || seen.has(id)) continue;
    if (it.state && it.state !== "trained" && it.state !== "created") continue;

    const langs = Array.isArray(it.languages) ? it.languages.map((l) => String(l).toLowerCase()) : [];
    const tags = Array.isArray(it.tags) ? it.tags.map((t) => String(t).trim()).filter(Boolean) : [];
    const title = String(it.title || id).trim();
    const desc = String(it.description || "").trim();
    const blobText = `${title} ${desc} ${tags.join(" ")}`;

    const hasZhLang = langs.some((l) => l === "zh" || l.startsWith("zh-") || l === "cmn");
    const hasKana = kanaRe.test(title);
    const hasHan = hanRe.test(blobText);
    if (!hasZhLang && !(hasHan && !hasKana)) continue;
    if (hasKana && !hasZhLang) continue;
    if (maleRe.test(blobText)) continue;

    const isPrivate = it.visibility === "private" || it.visibility === "unlist";
    if (!isPrivate && !femaleRe.test(blobText)) continue;

    seen.add(id);
    voices.push({
      id,
      title,
      languages: langs.filter((l) => l.startsWith("zh")).slice(0, 2),
      tags: tags.slice(0, 3),
      visibility: it.visibility || "",
    });
    if (voices.length >= 30) break;
  }

  return voices;
}

function bytesToBase64(bytes: Uint8Array): string {
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(bin);
}

function base64ToBytes(b64: string): Uint8Array {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

export async function synthesizeAndStoreFishClip(
  db: D1Database,
  envKey: string | undefined,
  opts: { text: string; reference_id?: string; model?: string; format?: string }
): Promise<{
  id: string;
  ext: string;
  mime: string;
  bytes: number;
  model: string;
  reference_id: string | null;
  text: string;
}> {
  const cfg = await getFishSettings(db);
  const fishKey = (cfg.fish_api_key || envKey || "").trim();
  if (!fishKey) throw new Error("Fish API key not configured");

  const text = (opts.text || "").trim();
  if (!text) throw new Error("text is required");

  const referenceId = (opts.reference_id ?? cfg.fish_voice_id ?? "").trim();
  const model = (opts.model || cfg.fish_model || DEFAULT_FISH_MODEL).trim();
  const format = (opts.format || "mp3").trim().toLowerCase();
  const ext = format === "wav" ? "wav" : format === "opus" ? "opus" : "mp3";

  const payload: Record<string, unknown> = { text, format: ext };
  if (referenceId) payload.reference_id = referenceId;

  const resp = await fetch("https://api.fish.audio/v1/tts", {
    method: "POST",
    headers: {
      Authorization: `Bearer ${fishKey}`,
      "Content-Type": "application/json",
      model,
    },
    body: JSON.stringify(payload),
  });

  if (!resp.ok) {
    let detail = `Fish Audio HTTP ${resp.status}`;
    try {
      const errObj = (await resp.json()) as { message?: string; error?: string; detail?: string };
      detail = errObj.message || errObj.error || errObj.detail || detail;
    } catch {}
    throw new Error(detail);
  }

  const buf = new Uint8Array(await resp.arrayBuffer());
  if (!buf.byteLength) throw new Error("Fish Audio returned empty audio");
  if (buf.byteLength > 1_400_000) throw new Error("Audio clip exceeds 1.4MB storage limit; split into shorter lines");

  const mime = resp.headers.get("Content-Type") || (ext === "wav" ? "audio/wav" : ext === "opus" ? "audio/ogg" : "audio/mpeg");
  const id = crypto.randomUUID().replace(/-/g, "").slice(0, 14);
  const now = Date.now();

  await db.batch([
    db.prepare(`DELETE FROM fish_clips WHERE created_at < ?1`).bind(now - CLIP_TTL_MS),
    db
      .prepare(`INSERT INTO fish_clips (id, mime, data_b64, text, created_at) VALUES (?1, ?2, ?3, ?4, ?5)`)
      .bind(id, mime, bytesToBase64(buf), text.slice(0, 500), now),
  ]);

  return {
    id,
    ext,
    mime,
    bytes: buf.byteLength,
    model,
    reference_id: referenceId || null,
    text,
  };
}

export async function serveFishClip(
  db: D1Database,
  rawId: string,
  cors: Record<string, string>
): Promise<Response> {
  const id = rawId.replace(/\.(mp3|wav|opus|ogg)$/i, "").trim();
  if (!/^[a-z0-9]+$/i.test(id)) {
    return new Response(JSON.stringify({ error: "Invalid clip id" }), {
      status: 400,
      headers: { "Content-Type": "application/json; charset=utf-8", ...cors },
    });
  }
  const row = await db
    .prepare(`SELECT mime, data_b64 FROM fish_clips WHERE id = ?1`)
    .bind(id)
    .first<{ mime: string; data_b64: string }>();
  if (!row) {
    return new Response(JSON.stringify({ error: "Clip not found" }), {
      status: 404,
      headers: { "Content-Type": "application/json; charset=utf-8", ...cors },
    });
  }
  const bytes = base64ToBytes(row.data_b64);
  return new Response(bytes, {
    status: 200,
    headers: {
      "Content-Type": row.mime || "audio/mpeg",
      "Content-Length": String(bytes.byteLength),
      "Cache-Control": "private, max-age=3600",
      ...cors,
    },
  });
}
