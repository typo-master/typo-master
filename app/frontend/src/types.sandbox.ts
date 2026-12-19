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
