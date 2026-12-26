// Sandbox workspaces: types for the product-side remote sandbox.

export type WorkspaceStatus =
  | "created"
  | "queued"
  | "running"
  | "done"
  | "failed"
  | "cancelled";

export interface WorkspaceArtifact {
  text?: string;
  truncated?: boolean;
  error?: string;
}

// The per-task sandbox the job ran in, as the worker signed it. `cgroup` false
// means the kernel enforced nothing beyond rlimits, and `reason` says why.
export interface WorkspaceSandboxInfo {
  cgroup?: boolean;
  reason?: string;
  oom_killed?: boolean;
  released?: boolean;
  leftover_killed?: boolean;
  limits?: Record<string, string>;
}

export interface WorkspaceResult {
  ok?: boolean;
  returncode?: number | null;
  stdout?: string;
  stderr?: string;
  timed_out?: boolean;
  cancelled?: boolean;
  sandboxed?: boolean;
  artifacts?: Record<string, WorkspaceArtifact>;
  receipt_verified?: boolean;
  receipt_problems?: string[];
  sandbox?: WorkspaceSandboxInfo;
}

export interface WorkspaceWaiting {
  reason: string;
  requires: string[];
}

export interface WorkspaceRecord {
  workspace_id: string;
  name: string;
  status: WorkspaceStatus;
  file_count: number;
  command: string;
  timeout: number;
  worker_id: string | null;
  created_at: string;
  updated_at: string;
  error: string | null;
  result: WorkspaceResult | null;
  waiting?: WorkspaceWaiting | null;
}

export interface WorkspaceRunnerRow {
  label: string;
  alive: boolean;
  capabilities: string[];
  version?: string | null;
}

export interface WorkspaceRunnerInfo {
  workers: number;
  fleet?: WorkspaceRunnerRow[];
  queue: { queued?: number; leased?: number; done?: number; failed?: number };
}

export interface WorkspaceListResponse {
  workspaces: WorkspaceRecord[];
}

export interface WorkspaceResponse {
  workspace: WorkspaceRecord;
}
