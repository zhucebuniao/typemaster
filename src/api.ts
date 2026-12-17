export interface HubNode {
  id: string;
  name: string;
  kind: string;
  capabilities: string[];
  meta: {
    os?: string;
    cpu?: string;
    gpu?: string;
    memory_gb?: number;
    python?: string;
    handlers?: string[];
  };
  last_seen_at: number;
  online: boolean;
}

export interface HubJob {
  id: string;
  type: string;
  target_capability: string;
  payload: Record<string, unknown>;
  status: "queued" | "running" | "completed" | "failed";
  worker_id: string | null;
  result: Record<string, unknown> | null;
  error: string | null;
  artifact_key: string | null;
  created_at: number;
  updated_at: number;
}

export interface HubConfig {
  url: string;
  token: string;
}

const STORAGE_KEY = "hybrid_hub_config_v1";

export function loadConfig(): HubConfig {
  const envUrl = (import.meta.env.VITE_HUB_URL as string | undefined) || "";
  const defaultUrl =
    envUrl ||
    (import.meta.env.PROD ? `${window.location.origin}/hub` : "http://127.0.0.1:8787");
  const fallback: HubConfig = {
    url: defaultUrl,
    token: "",
  };
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return fallback;
    const parsed = JSON.parse(raw) as Partial<HubConfig>;
    return {
      url: parsed.url || fallback.url,
      token: parsed.token || "",
    };
  } catch {
    return fallback;
  }
}

export function saveConfig(cfg: HubConfig): void {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(cfg));
}

function buildHeaders(token: string, extra?: Record<string, string>): HeadersInit {
  const headers: Record<string, string> = { ...(extra || {}) };
  if (token.trim()) {
    headers.Authorization = `Bearer ${token.trim()}`;
  }
  return headers;
}

function normalizeUrl(base: string): string {
  return base.trim().replace(/\/+$/, "");
}

export class AuthError extends Error {
  constructor() {
    super("Unauthorized");
    this.name = "AuthError";
  }
}

export async function checkHealth(cfg: HubConfig): Promise<{ ok: boolean; auth_required: boolean }> {
  const res = await fetch(`${normalizeUrl(cfg.url)}/api/health`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return (await res.json()) as { ok: boolean; auth_required: boolean };
}

export async function fetchNodes(cfg: HubConfig): Promise<HubNode[]> {
  const res = await fetch(`${normalizeUrl(cfg.url)}/api/nodes`, {
    headers: buildHeaders(cfg.token),
  });
  if (res.status === 401) throw new AuthError();
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = (await res.json()) as { nodes: HubNode[] };
  return data.nodes;
}

export async function fetchJobs(cfg: HubConfig): Promise<HubJob[]> {
  const res = await fetch(`${normalizeUrl(cfg.url)}/api/jobs`, {
    headers: buildHeaders(cfg.token),
  });
  if (res.status === 401) throw new AuthError();
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = (await res.json()) as { jobs: HubJob[] };
  return data.jobs;
}

export async function createJob(
  cfg: HubConfig,
  input: { type: string; target_capability: string; payload: Record<string, unknown> }
): Promise<HubJob> {
  const res = await fetch(`${normalizeUrl(cfg.url)}/api/jobs`, {
    method: "POST",
    headers: buildHeaders(cfg.token, { "Content-Type": "application/json" }),
    body: JSON.stringify(input),
  });
  if (!res.ok) {
    const err = await res.text();
    throw new Error(err || `HTTP ${res.status}`);
  }
  const data = (await res.json()) as { job: HubJob };
  return data.job;
}

export async function uploadFile(cfg: HubConfig, file: File): Promise<{ key: string; size: number }> {
  const params = new URLSearchParams({ filename: file.name });
  const res = await fetch(`${normalizeUrl(cfg.url)}/api/files?${params.toString()}`, {
    method: "POST",
    headers: buildHeaders(cfg.token, {
      "Content-Type": file.type || "application/octet-stream",
    }),
    body: file,
  });
  if (!res.ok) {
    const err = await res.text();
    throw new Error(err || `HTTP ${res.status}`);
  }
  return (await res.json()) as { key: string; size: number };
}

export function artifactDownloadUrl(cfg: HubConfig, key: string): string {
  const base = `${normalizeUrl(cfg.url)}/api/files/${encodeURIComponent(key)}`;
  if (cfg.token.trim()) {
    return `${base}?token=${encodeURIComponent(cfg.token.trim())}`;
  }
  return base;
}
