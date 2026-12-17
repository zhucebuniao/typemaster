import { useCallback, useEffect, useState } from "react";
import {
  artifactDownloadUrl,
  AuthError,
  checkHealth,
  createJob,
  fetchJobs,
  fetchNodes,
  type HubConfig,
  type HubJob,
  type HubNode,
  loadConfig,
  saveConfig,
  uploadFile,
} from "./api";

const TASK_TYPES = [
  { id: "ping", label: "ping", defaultPayload: '{"msg":"hello"}' },
  { id: "sysinfo", label: "sysinfo", defaultPayload: "{}" },
  { id: "gpu_check", label: "gpu_check", defaultPayload: '{"matrix_size":2048}' },
  { id: "echo_file", label: "echo_file", defaultPayload: "{}" },
];

const TARGETS = ["any", "mac", "gpu", "colab"];

function formatAgo(ts: number): string {
  const diff = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (diff < 5) return "just now";
  if (diff < 60) return `${diff}s ago`;
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  return `${Math.floor(diff / 3600)}h ago`;
}

export default function App() {
  const [config, setConfig] = useState<HubConfig>(() => loadConfig());
  const [draftConfig, setDraftConfig] = useState<HubConfig>(() => loadConfig());
  const [showSettings, setShowSettings] = useState(false);

  const [hubOnline, setHubOnline] = useState<boolean | null>(null);
  const [hubError, setHubError] = useState<string>("");
  const [authLocked, setAuthLocked] = useState(false);
  const [authError, setAuthError] = useState("");
  const [unlockToken, setUnlockToken] = useState("");
  const [nodes, setNodes] = useState<HubNode[]>([]);
  const [jobs, setJobs] = useState<HubJob[]>([]);
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);

  const [taskType, setTaskType] = useState("ping");
  const [target, setTarget] = useState("any");
  const [payloadText, setPayloadText] = useState('{"msg":"hello"}');
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState("");

  const refresh = useCallback(async () => {
    try {
      const health = await checkHealth(config);
      if (health.auth_required && !config.token.trim()) {
        setHubOnline(true);
        setAuthLocked(true);
        setNodes([]);
        setJobs([]);
        return;
      }
      const [nextNodes, nextJobs] = await Promise.all([
        fetchNodes(config),
        fetchJobs(config),
      ]);
      setHubOnline(true);
      setAuthLocked(false);
      setAuthError("");
      setHubError("");
      setNodes(nextNodes);
      setJobs(nextJobs);
    } catch (err) {
      if (err instanceof AuthError) {
        setHubOnline(true);
        setAuthLocked(true);
        setAuthError("Invalid API token");
        setNodes([]);
        setJobs([]);
        return;
      }
      setHubOnline(false);
      setHubError(err instanceof Error ? err.message : "Connection failed");
    }
  }, [config]);

  useEffect(() => {
    refresh();
    const timer = window.setInterval(refresh, 2500);
    return () => window.clearInterval(timer);
  }, [refresh]);

  function handleSelectTask(nextType: string) {
    setTaskType(nextType);
    const preset = TASK_TYPES.find((t) => t.id === nextType);
    if (preset) setPayloadText(preset.defaultPayload);
    setSubmitError("");
  }

  function handleSaveConfig(e: React.FormEvent) {
    e.preventDefault();
    const next = { url: draftConfig.url.trim(), token: draftConfig.token.trim() };
    saveConfig(next);
    setConfig(next);
    setShowSettings(false);
  }

  function handleUnlock(e: React.FormEvent) {
    e.preventDefault();
    setAuthError("");
    const next = { ...config, token: unlockToken.trim() };
    saveConfig(next);
    setConfig(next);
    setDraftConfig(next);
    setUnlockToken("");
  }

  function handleLock() {
    const next = { ...config, token: "" };
    saveConfig(next);
    setConfig(next);
    setDraftConfig(next);
    setNodes([]);
    setJobs([]);
    setAuthLocked(true);
  }

  async function handleDispatch(e: React.FormEvent) {
    e.preventDefault();
    setSubmitError("");
    let parsedPayload: Record<string, unknown> = {};
    try {
      parsedPayload = payloadText.trim() ? JSON.parse(payloadText) : {};
    } catch {
      setSubmitError("Invalid JSON payload");
      return;
    }

    setSubmitting(true);
    try {
      if (taskType === "echo_file") {
        if (!selectedFile && !parsedPayload.artifact_key) {
          setSubmitError("Select a file to upload to R2");
          setSubmitting(false);
          return;
        }
        if (selectedFile) {
          const uploaded = await uploadFile(config, selectedFile);
          parsedPayload = { ...parsedPayload, artifact_key: uploaded.key };
        }
      }

      const job = await createJob(config, {
        type: taskType,
        target_capability: target,
        payload: parsedPayload,
      });
      setSelectedJobId(job.id);
      setSelectedFile(null);
      await refresh();
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : "Dispatch failed");
    } finally {
      setSubmitting(false);
    }
  }

  const onlineCount = nodes.filter((n) => n.online).length;
  const activeJob = jobs.find((j) => j.id === selectedJobId) || jobs[0] || null;

  if (authLocked) {
    return (
      <div className="lock-shell">
        <form className="lock-box" onSubmit={handleUnlock}>
          <div className="lock-brand">
            <span className="brand-mark" aria-hidden="true" />
            <span className="brand-name">Hybrid Hub</span>
          </div>
          <label className="field">
            <span>API Token</span>
            <input
              type="password"
              value={unlockToken}
              onChange={(e) => setUnlockToken(e.target.value)}
              placeholder="Enter access token"
              autoFocus
              required
            />
          </label>
          {authError && <div className="form-error">{authError}</div>}
          <button type="submit" className="btn-primary full">
            Unlock
          </button>
        </form>
      </div>
    );
  }

  return (
    <div className="console-shell">
      <header className="topbar">
        <div className="topbar-left">
          <span className="brand-mark" aria-hidden="true" />
          <span className="brand-name">Hybrid Hub</span>
          <span className={`status-pill ${hubOnline ? "ok" : hubOnline === false ? "err" : ""}`}>
            <span className="dot" />
            {hubOnline ? "Connected" : hubOnline === false ? "Offline" : "Connecting"}
          </span>
        </div>

        <div className="topbar-right">
          <span className="hub-url-label">{config.url}</span>
          {config.token && (
            <button type="button" className="btn-ghost" onClick={handleLock}>
              Lock
            </button>
          )}
          <button
            type="button"
            className="btn-ghost"
            onClick={() => {
              setDraftConfig(config);
              setShowSettings((v) => !v);
            }}
          >
            {showSettings ? "Close" : "Connection"}
          </button>
        </div>
      </header>

      {showSettings && (
        <form className="settings-bar" onSubmit={handleSaveConfig}>
          <label className="field-inline">
            <span>Hub URL</span>
            <input
              type="url"
              value={draftConfig.url}
              onChange={(e) => setDraftConfig({ ...draftConfig, url: e.target.value })}
              placeholder="https://hub.<account>.workers.dev"
              required
            />
          </label>
          <label className="field-inline">
            <span>API Token</span>
            <input
              type="password"
              value={draftConfig.token}
              onChange={(e) => setDraftConfig({ ...draftConfig, token: e.target.value })}
              placeholder="Optional in local dev"
            />
          </label>
          <button type="submit" className="btn-primary">
            Save
          </button>
        </form>
      )}

      {hubOnline === false && (
        <div className="error-banner">
          Cannot reach Hub at <code>{config.url}</code> ({hubError}). Start local dev with{" "}
          <code>npm run dev</code> or update Connection.
        </div>
      )}

      <main className="workspace">
        <aside className="left-col">
          <section className="panel-section">
            <div className="section-head">
              <h2>Nodes</h2>
              <span className="meta-count">
                {onlineCount}/{nodes.length} online
              </span>
            </div>

            {nodes.length === 0 ? (
              <div className="empty-state">
                <p>No workers registered yet.</p>
                <pre className="cmd-snippet">{`python3 worker/worker.py \\\n  --hub ${config.url}${config.token ? " \\\n  --token <API_TOKEN>" : ""}`}</pre>
              </div>
            ) : (
              <ul className="node-list">
                {nodes.map((node) => (
                  <li key={node.id} className="node-row">
                    <div className="node-row-top">
                      <span className={`dot ${node.online ? "dot-ok" : "dot-off"}`} />
                      <span className="node-name">{node.name}</span>
                      <span className="node-kind">{node.kind}</span>
                      <span className="node-seen">{formatAgo(node.last_seen_at)}</span>
                    </div>
                    <div className="node-hw">
                      {node.meta.gpu || node.meta.cpu || node.meta.os || "unknown hardware"}
                      {node.meta.memory_gb ? ` · ${node.meta.memory_gb} GB` : ""}
                    </div>
                    <div className="tag-row">
                      {node.capabilities.map((cap) => (
                        <span key={cap} className="tag">
                          {cap}
                        </span>
                      ))}
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section className="panel-section">
            <div className="section-head">
              <h2>Dispatch</h2>
            </div>

            <form className="dispatch-form" onSubmit={handleDispatch}>
              <div className="form-row">
                <label className="field">
                  <span>Task</span>
                  <select value={taskType} onChange={(e) => handleSelectTask(e.target.value)}>
                    {TASK_TYPES.map((t) => (
                      <option key={t.id} value={t.id}>
                        {t.label}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="field">
                  <span>Target</span>
                  <select value={target} onChange={(e) => setTarget(e.target.value)}>
                    {TARGETS.map((t) => (
                      <option key={t} value={t}>
                        {t}
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              {taskType === "echo_file" && (
                <label className="field">
                  <span>File (uploads to R2)</span>
                  <input
                    type="file"
                    onChange={(e) => setSelectedFile(e.target.files?.[0] || null)}
                  />
                </label>
              )}

              <label className="field">
                <span>Payload (JSON)</span>
                <textarea
                  rows={3}
                  value={payloadText}
                  onChange={(e) => setPayloadText(e.target.value)}
                  spellCheck={false}
                />
              </label>

              {submitError && <div className="form-error">{submitError}</div>}

              <button type="submit" className="btn-primary full" disabled={submitting || !hubOnline}>
                {submitting ? "Dispatching..." : "Dispatch job"}
              </button>
            </form>
          </section>
        </aside>

        <section className="right-col">
          <div className="section-head">
            <h2>Jobs</h2>
            <span className="meta-count">{jobs.length} recent</span>
          </div>

          {jobs.length === 0 ? (
            <div className="empty-state">No jobs yet. Dispatch a ping or sysinfo task to test the loop.</div>
          ) : (
            <div className="jobs-split">
              <div className="job-list">
                {jobs.map((job) => {
                  const isSelected = activeJob?.id === job.id;
                  return (
                    <button
                      type="button"
                      key={job.id}
                      className={`job-row ${isSelected ? "selected" : ""}`}
                      onClick={() => setSelectedJobId(job.id)}
                    >
                      <span className={`job-status status-${job.status}`}>{job.status}</span>
                      <span className="job-type">{job.type}</span>
                      <span className="job-route">
                        {job.target_capability}
                        {job.worker_id ? ` → ${job.worker_id}` : ""}
                      </span>
                      <span className="job-id">{job.id}</span>
                      <span className="job-time">{formatAgo(job.created_at)}</span>
                    </button>
                  );
                })}
              </div>

              {activeJob && (
                <div className="job-detail">
                  <div className="detail-head">
                    <span className="detail-title">
                      {activeJob.type} <code>#{activeJob.id}</code>
                    </span>
                    <span className={`job-status status-${activeJob.status}`}>
                      {activeJob.status}
                    </span>
                  </div>

                  <div className="detail-meta">
                    <span>Target: {activeJob.target_capability}</span>
                    <span>Worker: {activeJob.worker_id || "—"}</span>
                    <span>Updated: {formatAgo(activeJob.updated_at)}</span>
                  </div>

                  {activeJob.artifact_key && (
                    <div className="artifact-bar">
                      <span>R2 Artifact: <code>{activeJob.artifact_key}</code></span>
                      <a
                        href={artifactDownloadUrl(config, activeJob.artifact_key)}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="artifact-link"
                      >
                        Download
                      </a>
                    </div>
                  )}

                  <div className="detail-block">
                    <div className="detail-label">Payload</div>
                    <pre className="json-view">
                      {JSON.stringify(activeJob.payload, null, 2)}
                    </pre>
                  </div>

                  {activeJob.result && (
                    <div className="detail-block">
                      <div className="detail-label">Result</div>
                      <pre className="json-view">
                        {JSON.stringify(activeJob.result, null, 2)}
                      </pre>
                    </div>
                  )}

                  {activeJob.error && (
                    <div className="detail-block">
                      <div className="detail-label">Error</div>
                      <pre className="json-view json-error">{activeJob.error}</pre>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </section>
      </main>
    </div>
  );
}
