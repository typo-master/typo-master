import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button, Empty, Input, Select, Tooltip, message } from "antd";
import {
  UploadSimple,
  Cube,
  ShieldCheck,
  ShieldSlash,
  Clock,
  FolderOpen,
  PlugsConnected,
  WarningCircle,
  XCircle,
  Play,
  StopCircle,
  Trash,
  CaretDown,
  CaretRight,
} from "@phosphor-icons/react";
import { PageHeader, Section } from "../components/PageParts";
import { useAuth } from "../contexts/AuthContext";
import {
  cancelWorkspace,
  createWorkspace,
  deleteWorkspace,
  fetchWorkspaceRunners,
  getWorkspace,
  listWorkspaces,
  runWorkspace,
} from "../api";
import type {
  WorkspaceRecord,
  WorkspaceRunnerInfo,
  WorkspaceStatus,
} from "../types.sandbox";
import "./sandbox.css";

const PRESET_COMMANDS = [
  "python3 main.py",
  "python3 -m pytest -q",
  "npm test",
  "node index.js",
  "go test ./...",
  "cargo test",
  "make",
];

const STATUS_META: Record<
  WorkspaceStatus,
  { label: string; tone: string }
> = {
  created: { label: "已上传", tone: "" },
  queued: { label: "排队中", tone: "is-running" },
  running: { label: "运行中", tone: "is-running" },
  done: { label: "已完成", tone: "is-ok" },
  failed: { label: "失败", tone: "is-bad" },
  cancelled: { label: "已取消", tone: "is-bad" },
};

const TERMINAL: WorkspaceStatus[] = ["done", "failed", "cancelled"];

function humanSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function relativeTime(iso: string): string {
  const ts = Date.parse(iso);
  if (!ts) return "";
  const diff = Math.max(0, Date.now() - ts);
  const m = Math.floor(diff / 60000);
  if (m < 1) return "刚刚";
  if (m < 60) return `${m} 分钟前`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h} 小时前`;
  return `${Math.floor(h / 24)} 天前`;
}

export default function SandboxPage() {
  const { authenticated } = useAuth();
  const [workspaces, setWorkspaces] = useState<WorkspaceRecord[]>([]);
  const [activeId, setActiveId] = useState<string>("");
  const [runners, setRunners] = useState<WorkspaceRunnerInfo | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [name, setName] = useState("");
  const [dragging, setDragging] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [command, setCommand] = useState("python3 main.py");
  const [timeoutSec, setTimeoutSec] = useState(300);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string>("");
  const [openFiles, setOpenFiles] = useState<Record<string, boolean>>({});
  const inputRef = useRef<HTMLInputElement>(null);
  const pollRef = useRef<number | null>(null);

  const active = useMemo(
    () => workspaces.find((w) => w.workspace_id === activeId) || null,
    [workspaces, activeId],
  );

  const upsert = useCallback((next: WorkspaceRecord) => {
    setWorkspaces((prev) => {
      const others = prev.filter((w) => w.workspace_id !== next.workspace_id);
      return [next, ...others];
    });
  }, []);

  const refreshRunners = useCallback(async () => {
    try {
      setRunners(await fetchWorkspaceRunners());
    } catch {
      setRunners(null);
    }
  }, []);

  const loadList = useCallback(async () => {
    try {
      const data = await listWorkspaces(50);
      setWorkspaces(data.workspaces);
      setActiveId((current) => current || (data.workspaces[0]?.workspace_id ?? ""));
    } catch (e) {
      // 401 means the session expired; the shared request helper already
      // dispatches the re-login event.
      setError(String(e));
    }
  }, []);

  useEffect(() => {
    if (!authenticated) return;
    void loadList();
    void refreshRunners();
    const id = window.setInterval(() => void refreshRunners(), 20000);
    return () => window.clearInterval(id);
  }, [authenticated, loadList, refreshRunners]);

  // Poll the active workspace while it is not terminal; stop as soon as it is.
  useEffect(() => {
    if (pollRef.current) {
      window.clearTimeout(pollRef.current);
      pollRef.current = null;
    }
    if (!authenticated || !active) return;
    if (TERMINAL.includes(active.status) || active.status === "created") return;
    let cancelled = false;
    const tick = async () => {
      if (cancelled) return;
      try {
        const data = await getWorkspace(active.workspace_id);
        upsert(data.workspace);
        if (!TERMINAL.includes(data.workspace.status)) {
          pollRef.current = window.setTimeout(tick, 1500);
        }
      } catch {
        pollRef.current = window.setTimeout(tick, 3000);
      }
    };
    pollRef.current = window.setTimeout(tick, 1000);
    return () => {
      cancelled = true;
      if (pollRef.current) window.clearTimeout(pollRef.current);
    };
  }, [authenticated, active?.workspace_id, active?.status, upsert]);

  const pickFile = (next: File | null) => {
    setError("");
    if (!next) return;
    if (!/\.(zip|tar|tar\.gz|tgz)$/i.test(next.name)) {
      setError("只支持 .zip / .tar / .tar.gz / .tgz 压缩包");
      return;
    }
    if (next.size > 8 * 1024 * 1024) {
      setError("压缩包不能超过 8 MB");
      return;
    }
    setFile(next);
    setName(next.name.replace(/\.(zip|tar\.gz|tgz|tar)$/i, ""));
  };

  const doUpload = async () => {
    if (!file) return;
    setUploading(true);
    setError("");
    try {
      const data = await createWorkspace(file, name || file.name);
      upsert(data.workspace);
      setActiveId(data.workspace.workspace_id);
      setFile(null);
      message.success(`已上传，共 ${data.workspace.file_count} 个文件`);
    } catch (e) {
      setError(String(e).replace(/^Error: /, ""));
    } finally {
      setUploading(false);
    }
  };

  const doRun = async () => {
    if (!active) return;
    const cmd = command.trim();
    if (!cmd) {
      setError("请输入要运行的命令");
      return;
    }
    setSubmitting(true);
    setError("");
    try {
      const data = await runWorkspace(active.workspace_id, cmd, timeoutSec);
      upsert(data.workspace);
    } catch (e) {
      setError(String(e).replace(/^Error: /, ""));
    } finally {
      setSubmitting(false);
    }
  };

  const doCancel = async () => {
    if (!active) return;
    try {
      const data = await cancelWorkspace(active.workspace_id);
      upsert(data.workspace);
    } catch (e) {
      setError(String(e).replace(/^Error: /, ""));
    }
  };

  const doDelete = async (workspaceId: string) => {
    try {
      await deleteWorkspace(workspaceId);
      setWorkspaces((prev) => prev.filter((w) => w.workspace_id !== workspaceId));
      if (activeId === workspaceId) setActiveId("");
    } catch (e) {
      setError(String(e).replace(/^Error: /, ""));
    }
  };

  const result = active?.result || null;
  const artifacts = result?.artifacts || {};
  const artifactEntries = Object.entries(artifacts);
  const isLive = active ? active.status === "queued" || active.status === "running" : false;
  const statusMeta = active ? STATUS_META[active.status] : null;

  if (!authenticated) {
    return (
      <div className="sbx-page">
        <PageHeader
          eyebrow="沙箱"
          title="在你的项目上安全地运行代码"
          lead="登录后上传项目、在隔离的远端 worker 上执行，并读取输出与产物。"
        />
        <div className="sbx-card">
          <Empty description="请先登录" />
        </div>
      </div>
    );
  }

  return (
    <div className="sbx-page">
      <PageHeader
        eyebrow="沙箱"
        title="在隔离环境中运行你的项目"
        lead="上传压缩包，命令在远端 bubblewrap 沙箱里执行：以 nobody 身份、无网络、只写自己的目录。输出与产物原样回传。"
      />

      <div className="sbx-grid">
        <div>
          <div className="sbx-card">
            {!active && (
              <>
                <div
                  className={`sbx-drop${dragging ? " is-dragging" : ""}`}
                  onClick={() => inputRef.current?.click()}
                  onDragOver={(e) => {
                    e.preventDefault();
                    setDragging(true);
                  }}
                  onDragLeave={() => setDragging(false)}
                  onDrop={(e) => {
                    e.preventDefault();
                    setDragging(false);
                    pickFile(e.dataTransfer.files?.[0] ?? null);
                  }}
                  role="button"
                  tabIndex={0}
                  onKeyDown={(e) => e.key === "Enter" && inputRef.current?.click()}
                >
                  <UploadSimple size={28} />
                  <span className="sbx-drop-title">
                    {file ? file.name : "拖入或点击选择项目压缩包"}
                  </span>
                  <span className="sbx-drop-hint">
                    .zip / .tar / .tar.gz / .tgz，最大 8 MB，最多 2000 个文件
                  </span>
                  <input
                    ref={inputRef}
                    type="file"
                    accept=".zip,.tar,.tar.gz,.tgz"
                    onChange={(e) => pickFile(e.target.files?.[0] ?? null)}
                  />
                </div>
                {file && (
                  <div className="sbx-uploaded" style={{ marginTop: "var(--s-200)" }}>
                    <div className="sbx-uploaded-meta">
                      <span className="sbx-uploaded-name">{file.name}</span>
                      <span className="sbx-uploaded-sub">{humanSize(file.size)}</span>
                    </div>
                    <div className="sbx-runbar" style={{ marginTop: 0, flex: "0 0 220px" }}>
                      <Input
                        value={name}
                        onChange={(e) => setName(e.target.value)}
                        placeholder="工作区名称"
                        maxLength={64}
                      />
                      <Button type="primary" loading={uploading} onClick={doUpload}>
                        上传
                      </Button>
                    </div>
                  </div>
                )}
                {error && <p className="sbx-error">{error}</p>}
              </>
            )}

            {active && (
              <>
                <div className="sbx-uploaded">
                  <div className="sbx-uploaded-meta">
                    <span className="sbx-uploaded-name">{active.name}</span>
                    <span className="sbx-uploaded-sub">
                      {active.file_count} 个文件 · 上传于 {relativeTime(active.created_at)}
                    </span>
                  </div>
                  <div style={{ display: "flex", gap: "var(--s-75)" }}>
                    <Button size="small" onClick={() => setActiveId("")}>
                      换一个
                    </Button>
                    <Tooltip title="删除这个工作区">
                      <Button
                        size="small"
                        danger
                        icon={<Trash size={14} />}
                        onClick={() => void doDelete(active.workspace_id)}
                      />
                    </Tooltip>
                  </div>
                </div>

                <div className="sbx-run-head">
                  <span className="sbx-run-cmd">在工作区根目录执行</span>
                  {statusMeta && (
                    <span className={`sbx-status ${statusMeta.tone}`}>
                      {(isLive) && <Clock size={12} />}
                      {statusMeta.label}
                    </span>
                  )}
                </div>

                <input
                  className="sbx-cmd"
                  value={command}
                  onChange={(e) => setCommand(e.target.value)}
                  placeholder="python3 main.py"
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !isLive) void doRun();
                  }}
                  disabled={isLive}
                />
                <div className="sbx-presets">
                  {PRESET_COMMANDS.map((c) => (
                    <button
                      key={c}
                      className="sbx-preset"
                      onClick={() => setCommand(c)}
                      disabled={isLive}
                    >
                      {c}
                    </button>
                  ))}
                </div>

                <div className="sbx-runbar">
                  <Select
                    value={timeoutSec}
                    onChange={setTimeoutSec}
                    style={{ width: 132 }}
                    disabled={isLive}
                    options={[
                      { value: 60, label: "60 秒" },
                      { value: 300, label: "5 分钟" },
                      { value: 900, label: "15 分钟" },
                      { value: 1800, label: "30 分钟" },
                    ]}
                  />
                  {isLive ? (
                    <Button danger icon={<StopCircle size={16} />} onClick={doCancel} block>
                      取消运行
                    </Button>
                  ) : (
                    <Button
                      type="primary"
                      icon={<Play size={16} />}
                      loading={submitting}
                      onClick={doRun}
                      block
                    >
                      运行
                    </Button>
                  )}
                </div>

                {error && <p className="sbx-error">{error}</p>}

                {active.status !== "created" && (
                  <>
                    <div className="sbx-meta-row">
                      <span>
                        <ShieldCheck size={14} /> 沙箱：{result?.sandboxed === false ? "未隔离" : "bubblewrap · nobody"}
                      </span>
                      {active.worker_id && (
                        <span>
                          <PlugsConnected size={14} /> worker: {active.worker_id}
                        </span>
                      )}
                      {result?.returncode !== undefined && result?.returncode !== null && (
                        <span>exit {result.returncode}</span>
                      )}
                      {result?.timed_out && <span className="sbx-status is-bad">超时</span>}
                      {result?.sandbox?.cgroup === true && (
                        <span>
                          <ShieldCheck size={14} /> 独立 cgroup{result.sandbox.oom_killed ? " · 触发内存上限" : ""}
                        </span>
                      )}
                      {result?.sandbox?.cgroup === false && (
                        <span className="is-bad">
                          <ShieldSlash size={14} /> 仅 rlimit（无 cgroup）
                        </span>
                      )}
                    </div>

                    {result?.sandbox?.cgroup === false && Boolean(result.sandbox.reason) && (
                      <p className="sbx-note">
                        {`内核未提供每任务 cgroup：${result.sandbox.reason}`}
                      </p>
                    )}

                    {active.status === "queued" && active.waiting?.reason && (
                      <p className="sbx-note">
                        <WarningCircle size={12} /> {active.waiting.reason}
                      </p>
                    )}

                    {active.error && (
                      <div className="sbx-io is-empty">
                        <div className="sbx-io-head">
                          <span>
                            <WarningCircle size={12} /> 运行失败
                          </span>
                        </div>
                        <pre>{active.error}</pre>
                      </div>
                    )}

                    {result && (
                      <>
                        {Boolean(result.receipt_verified) ? (
                          <p className="sbx-receipt is-ok">
                            <ShieldCheck size={14} /> 回执已签名并验证
                          </p>
                        ) : active.status === "done" || active.status === "failed" ? (
                          <p className="sbx-receipt is-bad">
                            <ShieldSlash size={14} /> 回执未通过验证
                            {Array.isArray(result.receipt_problems) && result.receipt_problems.length > 0
                              ? `（${result.receipt_problems.join("；")}）`
                              : ""}
                          </p>
                        ) : null}

                        <div className="sbx-io">
                          <div className="sbx-io-head">
                            <span>stdout</span>
                          </div>
                          <pre>{result.stdout || "（无输出）"}</pre>
                        </div>

                        {Boolean(result.stderr) && (
                          <div className="sbx-io">
                            <div className="sbx-io-head">
                              <span>stderr</span>
                            </div>
                            <pre>{result.stderr}</pre>
                          </div>
                        )}

                        <div className="sbx-files">
                          <div className="sec-head">
                            <div>
                              <h2 className="title-2 sec-title">产物 · {artifactEntries.length} 个文件</h2>
                              <p className="body-6 sec-lead">worker 从任务工作目录收回的文件（已在边界内解析，符号链接逃逸会被拒绝）。</p>
                            </div>
                          </div>
                          {artifactEntries.length === 0 && (
                            <div className="sbx-empty">没有回到任何文件。</div>
                          )}
                          {artifactEntries.map(([path, payload]) => (
                            <div className="sbx-file" key={path}>
                              <div
                                className="sbx-file-head"
                                onClick={() =>
                                  setOpenFiles((prev) => ({ ...prev, [path]: !prev[path] }))
                                }
                              >
                                <span className="sbx-file-path">
                                  {openFiles[path] ? <CaretDown size={12} /> : <CaretRight size={12} />}{" "}
                                  {path}
                                </span>
                                {payload?.truncated && (
                                  <span className="sbx-history-sub">已截断</span>
                                )}
                              </div>
                              {openFiles[path] && (
                                <>
                                  {payload?.error ? (
                                    <div className="sbx-file-note">{payload.error}</div>
                                  ) : (
                                    <div className="sbx-file-body">
                                      <pre>{payload?.text || "（空文件）"}</pre>
                                    </div>
                                  )}
                                </>
                              )}
                            </div>
                          ))}
                        </div>
                      </>
                    )}
                  </>
                )}
              </>
            )}
          </div>
        </div>

        <aside className="sbx-side">
          <div className="sbx-card">
            <div className="sbx-worker-line">
              <span className={`sbx-dot${runners && runners.workers > 0 ? " is-live" : ""}`} />
              {runners ? (
                <span>
                  {runners.workers > 0
                    ? `${runners.workers} 个 worker 在线`
                    : "暂无在线 worker"}
                </span>
              ) : (
                <span>worker 状态不可用</span>
              )}
            </div>
            {runners && (
              <p className="sbx-note" style={{ marginTop: "var(--s-75)" }}>
                排队 {runners.queue.queued ?? 0} · 运行中 {runners.queue.leased ?? 0} ·
                已完成 {runners.queue.done ?? 0}
              </p>
            )}
            {runners && runners.workers === 0 && (
              <p className="sbx-note" style={{ marginTop: "var(--s-75)", color: "var(--warning)" }}>
                任务会留在队列里等待：worker 上线后会领取并执行。
              </p>
            )}
            {runners?.fleet && runners.fleet.length > 0 && (
              <ul className="sbx-fleet" aria-label="worker 能力">
                {runners.fleet.map((row, i) => (
                  <li key={`${row.label || "worker"}-${i}`} className="sbx-fleet-row">
                    <span className={`sbx-dot${row.alive ? " is-live" : ""}`} />
                    <span className="sbx-fleet-name">{row.label || "worker"}</span>
                    {row.version && <span className="sbx-fleet-ver mono">{row.version}</span>}
                    <span className="sbx-fleet-caps">
                      {row.capabilities.length === 0
                        ? "无能力上报"
                        : row.capabilities.join(" · ")}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="sbx-card">
            <Section title="隔离边界" lead="每次运行都在远端 worker 的 bubblewrap 命名空间里。">
              <p className="sbx-note">
                <Cube size={13} /> 以 <code>nobody</code> 身份运行，空 capability 集；<br />
                <ShieldCheck size={13} /> 无网络；只读系统目录，仅工作区可写；<br />
                <XCircle size={13} /> 进程、挂载、用户命名空间全部独立；<br />
                <FolderOpen size={13} /> 产物在边界内解析，符号链接逃逸被拒绝。
              </p>
            </Section>
          </div>

          <div className="sbx-card">
            <Section title="最近" lead="你的工作区（最新的在前）。">
              {workspaces.length === 0 && <div className="sbx-empty">还没有工作区。</div>}
              {workspaces.map((w) => (
                <button
                  key={w.workspace_id}
                  className={`sbx-history-item${w.workspace_id === activeId ? " is-active" : ""}`}
                  onClick={() => setActiveId(w.workspace_id)}
                >
                  <span className="sbx-history-name">{w.name}</span>
                  <span className="sbx-history-sub">
                    {STATUS_META[w.status]?.label ?? w.status} · {relativeTime(w.updated_at)}
                  </span>
                </button>
              ))}
            </Section>
          </div>
        </aside>
      </div>
    </div>
  );
}
