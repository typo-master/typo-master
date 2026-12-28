import type {
  CapabilityPayload,
  ChatMessageResponse,
  ConversationCreateResponse,
  MCPCatalogListResponse,
  MCPExecuteResponse,
  MCPListResponse,
  MCPServerRecord,
  SkillListResponse,
  SkillRecord,
  SkillExecuteResponse,
  WorkflowRequest,
  WorkflowTaskResponse,
  GoalPlanResponse,
  GoalConfirmRequest,
  PermissionsResponse
} from "./types";

export interface LLMRequestConfig {
  enabled: boolean;
  base_url: string;
  model: string;
  api_key: string;
  timeout: number;
  max_output_tokens: number;
}

const BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "http://127.0.0.1:50120";

let _refreshing: Promise<string | null> | null = null;

/** Refresh the short-lived JWT using the stored refresh token (deduplicated). */
async function trySilentRefresh(): Promise<string | null> {
  const refreshToken = localStorage.getItem("typomaster_refresh");
  if (!refreshToken) return null;
  if (_refreshing) return _refreshing;
  _refreshing = (async () => {
    try {
      const res = await fetch(`${BASE_URL}/api/v1/auth/refresh`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: refreshToken }),
      });
      if (!res.ok) return null;
      const data = await res.json();
      if (!data.token) return null;
      localStorage.setItem("typomaster_jwt", data.token);
      if (data.refresh_token) localStorage.setItem("typomaster_refresh", data.refresh_token);
      return data.token as string;
    } catch {
      return null;
    } finally {
      _refreshing = null;
    }
  })();
  return _refreshing;
}

/** Public helper so AuthContext can persist refresh tokens on login. */
export function setRefreshToken(token: string | null) {
  if (token) localStorage.setItem("typomaster_refresh", token);
  else localStorage.removeItem("typomaster_refresh");
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const token = localStorage.getItem("typomaster_jwt");
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(init?.headers as Record<string, string> ?? {})
  };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  let response = await fetch(`${BASE_URL}${path}`, {
    headers,
    ...init
  });

  if (response.status === 401) {
    // One silent refresh attempt before forcing a re-login.
    const refreshed = await trySilentRefresh();
    if (refreshed) {
      headers["Authorization"] = `Bearer ${refreshed}`;
      response = await fetch(`${BASE_URL}${path}`, { headers, ...init });
    }
    if (response.status === 401) {
      localStorage.removeItem("typomaster_jwt");
      localStorage.removeItem("typomaster_refresh");
      localStorage.removeItem("typomaster_user");
      window.dispatchEvent(new CustomEvent("auth:unauthorized"));
    }
  }

  if (!response.ok) {
    const payload = await response.text();
    throw new Error(`HTTP ${response.status}: ${payload}`);
  }
  return response.json() as Promise<T>;
}

export interface GithubAccount {
  account_id: string;
  username: string;
  display_name?: string;
  avatar_url?: string;
  scopes?: string[];
  credential_type?: string;
  credential_level?: "broad" | "fine";
  can_write?: boolean;
  label?: string;
  token_expires_at?: string | null;
  is_primary?: boolean;
  active?: boolean;
}

export async function fetchGithubAccounts(): Promise<{
  accounts: GithubAccount[];
  active_account_id: string | null;
  github_app_available?: boolean;
}> {
  return request("/api/v1/auth/github/accounts");
}

export async function activateGithubAccount(accountId: string) {
  return request(`/api/v1/auth/github/accounts/${accountId}/activate`, { method: "POST" });
}

export async function unbindGithubAccount(accountId: string) {
  return request(`/api/v1/auth/github/accounts/${accountId}`, { method: "DELETE" });
}

export interface CredentialKind {
  type: string;
  label: string;
  level: string;
  repo_scoped: boolean;
  read_write_split: boolean;
  short_lived: boolean;
  how_to_get: string;
}

export async function fetchAuthMe() {
  return request("/api/v1/auth/me");
}

export interface LlmUsageSummary {
  calls: number;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  amount_usd: number;
}

/** This month's free platform-token allowance. */
export interface LlmQuota {
  granted: number;
  used: number;
  remaining: number;
  exhausted: boolean;
  percent_used: number;
}

export interface LlmNextStep {
  /** "configure_own_key" today: add your own OpenAI-compatible key. */
  action: string;
  /** Product route to act on it (e.g. "/settings"). */
  path: string;
  fields?: string[];
  resets_on?: string;
  monthly_grant?: number;
}

export interface LlmUsagePayload {
  authenticated: boolean;
  period: "month" | "all";
  usage: LlmUsageSummary | null;
  /** null when not logged in, or when asking for the all-time view. */
  quota: LlmQuota | null;
  /** "available" | "exhausted" | "month_view_only"; absent when anonymous. */
  quota_state?: string;
  /** What to do when the allowance is spent (own key on /settings). */
  next_step?: LlmNextStep;
  platform_llm_enabled: boolean;
  pricing?: Record<string, { input_per_million: number; output_per_million: number }>;
}

export async function fetchLlmUsage(monthly = true): Promise<LlmUsagePayload> {
  return request<LlmUsagePayload>(`/api/v1/llm/usage?monthly=${monthly ? "true" : "false"}`);
}

/** Log in by pasting a GitHub token; used when OAuth is not configured. */
export async function tokenLogin(token: string) {
  return request("/api/v1/auth/token-login", {
    method: "POST",
    body: JSON.stringify({ token }),
  });
}

export async function logoutSession(revokeGithub = false) {
  return request("/api/v1/auth/logout", {
    method: "POST",
    body: JSON.stringify({ revoke_github: revokeGithub }),
  });
}

export async function fetchCredentialKinds(): Promise<{ kinds: CredentialKind[]; needed_permissions: string[] }> {
  return request("/api/v1/auth/github/credential-kinds");
}

export async function bindGithubToken(token: string, displayName?: string) {
  return request("/api/v1/auth/github/token", {
    method: "POST",
    body: JSON.stringify({ token, display_name: displayName }),
  });
}

export async function fetchCapabilities(): Promise<CapabilityPayload> {
  return request<CapabilityPayload>("/api/v1/capabilities");
}

export async function createConversation(): Promise<ConversationCreateResponse> {
  return request<ConversationCreateResponse>("/api/v1/conversations", {
    method: "POST"
  });
}

export async function sendChatMessage(
  conversationId: string,
  message: string,
  llmConfig?: LLMRequestConfig
): Promise<ChatMessageResponse> {
  return request<ChatMessageResponse>(
    `/api/v1/conversations/${conversationId}/messages`,
    {
      method: "POST",
      body: JSON.stringify({ message, ...(llmConfig ? { llm_config: llmConfig } : {}) })
    }
  );
}

export interface StreamEvent {
  type: "text_delta" | "tool_use" | "tool_result" | "message" | "error" | "warning";
  text?: string;
  tool?: string;
  input?: Record<string, unknown>;
  id?: string;
  output?: unknown;
  is_error?: boolean;
  error?: string;
  message?: string;
  /** Stable machine code, e.g. "llm_quota" when the free allowance is spent. */
  code?: string;
  /** The month's allowance at refusal time (only on code="llm_quota"). */
  quota?: LlmQuota | null;
  /** Where to get more tokens (only on code="llm_quota"). */
  next_step?: LlmNextStep;
}

export async function* streamChatMessage(
  conversationId: string,
  message: string,
  llmConfig?: LLMRequestConfig
): AsyncGenerator<StreamEvent> {
  const token = localStorage.getItem("typomaster_jwt");
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(token ? { Authorization: `Bearer ${token}` } : {})
  };
  const resp = await fetch(
    `${BASE_URL}/api/v1/conversations/${conversationId}/stream`,
    {
      method: "POST",
      headers,
      body: JSON.stringify({ message, ...(llmConfig ? { llm_config: llmConfig } : {}) })
    }
  );
  if (resp.status === 401) {
    localStorage.removeItem("typomaster_jwt");
    localStorage.removeItem("typomaster_user");
    window.dispatchEvent(new CustomEvent("auth:unauthorized"));
  }
  if (!resp.ok || !resp.body) {
    throw new Error(`stream failed: ${resp.status}`);
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const frames = buffer.split("\n\n");
    buffer = frames.pop() ?? "";
    for (const frame of frames) {
      const line = frame.split("\n").find((l) => l.startsWith("data: "));
      if (!line) continue;
      const payload = line.slice(6);
      try {
        yield JSON.parse(payload) as StreamEvent;
      } catch {
        // skip malformed frames
      }
    }
  }
}

export async function runWorkflow(payload: WorkflowRequest): Promise<WorkflowTaskResponse> {
  return request<WorkflowTaskResponse>("/api/v1/agent/workflows", {
    method: "POST",
    body: JSON.stringify(payload)
  });
}

export async function getWorkflowTask(taskId: string): Promise<WorkflowTaskResponse> {
  return request<WorkflowTaskResponse>(`/api/v1/agent/workflows/${taskId}`);
}

export async function planGithubGoal(
  goal: string,
  limit = 5,
  minStars = 0,
  githubToken?: string,
  llmConfig?: GoalConfirmRequest["llm_config"]
): Promise<GoalPlanResponse> {
  return request<GoalPlanResponse>("/api/v1/agent/goals/plan", {
    method: "POST",
    body: JSON.stringify({ goal, limit, min_stars: minStars, github_token: githubToken, llm_config: llmConfig })
  });
}

export async function confirmGithubGoal(
  planId: string,
  payload: GoalConfirmRequest
): Promise<WorkflowTaskResponse> {
  return request<WorkflowTaskResponse>(`/api/v1/agent/goals/${planId}/confirm`, {
    method: "POST",
    body: JSON.stringify(payload)
  });
}

export async function executeSkill(
  skillName: string,
  params: Record<string, unknown>,
  skill?: Record<string, unknown>,
  conversationId = ""
): Promise<SkillExecuteResponse> {
  return request<SkillExecuteResponse>("/api/v1/skills/execute", {
    method: "POST",
    body: JSON.stringify({
      skill_name: skillName,
      params,
      skill,
      conversation_id: conversationId
    })
  });
}

export async function listSkills(): Promise<SkillListResponse> {
  return request<SkillListResponse>("/api/v1/skills");
}

export async function upsertSkill(
  skillName: string,
  skill: SkillRecord
): Promise<{ success: boolean; skill: SkillRecord }> {
  return request<{ success: boolean; skill: SkillRecord }>(
    `/api/v1/skills/${encodeURIComponent(skillName)}`,
    {
      method: "PUT",
      body: JSON.stringify({ skill })
    }
  );
}

export async function deleteSkill(
  skillName: string
): Promise<{ success: boolean; skill_name: string }> {
  return request<{ success: boolean; skill_name: string }>(
    `/api/v1/skills/${encodeURIComponent(skillName)}`,
    {
      method: "DELETE"
    }
  );
}

export async function listMCPServers(): Promise<MCPListResponse> {
  return request<MCPListResponse>("/api/v1/mcp/servers");
}

export async function listMCPCatalog(query = ""): Promise<MCPCatalogListResponse> {
  const suffix = query.trim() ? `?q=${encodeURIComponent(query.trim())}` : "";
  return request<MCPCatalogListResponse>(`/api/v1/mcp/catalog${suffix}`);
}

export async function installMCPCatalog(
  catalogId: string,
  overrides: Record<string, unknown>
): Promise<{ success: boolean; server: MCPServerRecord }> {
  return request<{ success: boolean; server: MCPServerRecord }>(
    `/api/v1/mcp/catalog/${encodeURIComponent(catalogId)}/install`,
    {
      method: "POST",
      body: JSON.stringify({ overrides })
    }
  );
}

export async function upsertMCPServer(
  serverId: string,
  server: MCPServerRecord
): Promise<{ success: boolean; server: MCPServerRecord }> {
  return request<{ success: boolean; server: MCPServerRecord }>(
    `/api/v1/mcp/servers/${encodeURIComponent(serverId)}`,
    {
      method: "PUT",
      body: JSON.stringify({ server })
    }
  );
}

export async function deleteMCPServer(
  serverId: string
): Promise<{ success: boolean; server_id: string }> {
  return request<{ success: boolean; server_id: string }>(
    `/api/v1/mcp/servers/${encodeURIComponent(serverId)}`,
    {
      method: "DELETE"
    }
  );
}

export async function probeMCPServer(serverId: string): Promise<MCPExecuteResponse> {
  return request<MCPExecuteResponse>(
    `/api/v1/mcp/servers/${encodeURIComponent(serverId)}/probe`,
    {
      method: "POST"
    }
  );
}

export async function executeMCPTool(
  serverId: string,
  toolName: string,
  argumentsPayload: Record<string, unknown>
): Promise<MCPExecuteResponse> {
  return request<MCPExecuteResponse>("/api/v1/mcp/execute", {
    method: "POST",
    body: JSON.stringify({
      server_id: serverId,
      tool_name: toolName,
      arguments: argumentsPayload
    })
  });
}

export async function fetchPermissions(): Promise<PermissionsResponse> {
  return request<PermissionsResponse>("/api/v1/permissions");
}

export async function updatePermissions(
  permissions: Record<string, boolean>
): Promise<PermissionsResponse> {
  return request<PermissionsResponse>("/api/v1/permissions", {
    method: "PUT",
    body: JSON.stringify({ permissions })
  });
}

// --------------------------------------------------------------------------- //
// Sandbox workspaces (upload → run on a remote confined worker → read back)
// --------------------------------------------------------------------------- //

export async function listWorkspaces(limit = 50): Promise<import("./types.sandbox").WorkspaceListResponse> {
  return request<import("./types.sandbox").WorkspaceListResponse>(`/api/v1/workspaces?limit=${limit}`);
}

export async function createWorkspace(file: File, name = ""): Promise<import("./types.sandbox").WorkspaceResponse> {
  const token = localStorage.getItem("typomaster_jwt");
  const form = new FormData();
  form.append("file", file);
  form.append("name", name || file.name);
  // Multipart: do not set Content-Type, the browser adds the boundary.
  const res = await fetch(`${BASE_URL}/api/v1/workspaces`, {
    method: "POST",
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    body: form,
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return res.json();
}

export async function getWorkspace(workspaceId: string): Promise<import("./types.sandbox").WorkspaceResponse> {
  return request<import("./types.sandbox").WorkspaceResponse>(`/api/v1/workspaces/${workspaceId}`);
}

export async function runWorkspace(
  workspaceId: string,
  command: string,
  timeout = 300,
  artifacts?: string[],
): Promise<import("./types.sandbox").WorkspaceResponse> {
  return request<import("./types.sandbox").WorkspaceResponse>(`/api/v1/workspaces/${workspaceId}/run`, {
    method: "POST",
    body: JSON.stringify({ command, timeout, artifacts: artifacts ?? null }),
  });
}

export async function cancelWorkspace(workspaceId: string): Promise<import("./types.sandbox").WorkspaceResponse> {
  return request<import("./types.sandbox").WorkspaceResponse>(`/api/v1/workspaces/${workspaceId}/cancel`, {
    method: "POST",
  });
}

export async function deleteWorkspace(workspaceId: string): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>(`/api/v1/workspaces/${workspaceId}`, { method: "DELETE" });
}

export async function fetchWorkspaceRunners(): Promise<import("./types.sandbox").WorkspaceRunnerInfo> {
  return request<import("./types.sandbox").WorkspaceRunnerInfo>(`/api/v1/workspaces/-/runners`);
}
