export type UnitSnap = {
  unit: string;
  state: [string, string];
  running: boolean;
  busy: boolean;
};

export type ScopeSnap = {
  name: string;
  kind: string;
  repo: string;
  label: string;
  total_runners: number;
  running: number;
  busy: number;
  queued: number;
  in_progress: number;
  poll_error: string;
  quiet_for: number | null;
  recent_starts: string[];
  paused: boolean;
  pinned_target: number | null;
  units: UnitSnap[];
};

export type Override = { paused?: boolean; pin?: number };

export type ControlResult = {
  ok?: boolean;
  error?: string;
  [key: string]: unknown;
};

export type Job = {
  id: string;
  kind: string;
  status: "pending" | "running" | "ok" | "error" | "cancelled";
  progress: string[];
  result: unknown;
  error: string;
  created: number;
  started: number | null;
  finished: number | null;
};

export type JobAccepted = {
  status: string;
  job: Job;
  operation_id?: string;
};

export type ApiKey = {
  id: string;
  name: string;
  scopes: string[];
  created_at?: number;
  expires_at?: number | null;
  revoked_at?: number | null;
  last_used_at?: number | null;
  rate_limit?: number;
};

export type ApiKeyCreated = { ok: boolean; key: ApiKey; secret: string };

export type ClientSession = {
  id: string;
  created_at?: number | null;
  last_seen_at?: number | null;
  expires_in: number;
  client_ip?: string;
  user_agent?: string;
  current?: boolean;
};

export type ClientsResponse = {
  sessions: ClientSession[];
  active_api_keys: number;
};

export type AuditEntry = {
  ts: number;
  action: string;
  target?: string;
  result?: string;
  client_ip?: string;
  gh_account?: string;
  key_id?: string;
  key_name?: string;
  request_id?: string;
  method?: string;
  route?: string;
  params?: unknown;
};

export type Plan = {
  actions: { verb: string; unit: string; scope: string }[];
  want: Record<string, number>;
  notes: Record<string, string>;
};

export type ThermalReading = { name: string; temp_c: number };
export type LastTick = {
  at: number;
  mem_available_mib: number;
  mem_total_mib: number;
  swap_free_pct: number | null;
  cpu_usage_pct: number | null;
  disk_mount: string;
  disk_total_mib: number;
  disk_available_mib: number;
  disk_free_pct: number | null;
  runner_rss_mib: number;
  runner_processes: number;
  runner_disk_mib: number;
  thermals?: {
    cpu: ThermalReading[];
    disks: ThermalReading[];
    ram: ThermalReading[];
  };
  budget: { remaining: number; limit: number };
  plan: Plan;
  scopes: ScopeSnap[];
};

export type ScopeConfig = {
  name: string;
  kind: string;
  repo: string;
  runner_units: string[];
  watch_repos: string[];
};

export type DaemonSnapshot = {
  dry_run: boolean;
  poll_interval: number;
  github_poll_interval: number;
  ui_tick_interval: number;
  global_max_busy: number;
  idle_per_scope: number;
  warm_per_active_scope: number;
  drain_grace_seconds: number;
  start_settle_seconds: number;
  installed_units: string[];
  scopes: ScopeConfig[];
  overrides: Record<string, Override>;
  last_tick: LastTick | null;
};

export type StatusResponse = {
  version: string;
  web: { bind: string[]; port: number };
  daemon: DaemonSnapshot;
};

export type SessionResponse = {
  csrf: string | null;
  kind: string;
  gh_host: string;
  gh_account: string;
};

export type RunnerRow = {
  unit: string;
  scope: string;
  installed: boolean;
  running: boolean;
  busy: boolean;
  state: [string, string];
};

export type RunnersResponse = {
  configured: RunnerRow[];
  installed: string[];
  orphans: string[];
};

export type BudgetResponse = {
  remaining: number;
  limit: number;
  at: number | null;
};

export type SetupResponse = {
  configured: boolean;
  gh_host: string;
  gh_account: string;
  gh_config_dir: string;
  bind: string[];
  port: number;
  token_file: string;
  audit_file: string;
  runner_root: string;
  runner_user: string;
  runner_version: string;
};

export type GhAccount = { host: string; account: string; active: boolean };

export type GhAccountsResponse = {
  accounts: GhAccount[];
  status: unknown;
};

export type SetupPayload = {
  gh_host?: string;
  gh_account?: string;
  gh_config_dir?: string;
  bind?: string[];
  port?: number;
  runner_root?: string;
  runner_user?: string;
  runner_version?: string;
};

export type SetupSaveResponse = {
  ok: boolean;
  reload: unknown;
  restart_required: boolean;
};

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
    this.name = "ApiError";
  }
}

let csrf: string | null = null;

export function setCsrf(value: string | null): void {
  csrf = value;
}

export function getCsrf(): string | null {
  return csrf;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body) headers.set("Content-Type", "application/json");
  const method = (init.method ?? "GET").toUpperCase();
  if (csrf && method !== "GET" && method !== "HEAD") {
    headers.set("X-CSRF-Token", csrf);
  }
  const res = await fetch(path, { ...init, headers, credentials: "same-origin" });
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`;
    try {
      const data = (await res.json()) as { error?: string };
      if (data.error) message = data.error;
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(res.status, message);
  }
  return (await res.json()) as T;
}

export const api = {
  session: () => request<SessionResponse>("/api/session"),
  login: (token: string) =>
    request<{ ok: boolean; csrf: string }>("/api/login", {
      method: "POST",
      body: JSON.stringify({ token }),
    }),
  logout: () =>
    request<{ ok: boolean }>("/api/logout", {
      method: "POST",
      body: JSON.stringify({}),
    }),
  status: () => request<StatusResponse>("/api/status"),
  runners: () => request<RunnersResponse>("/api/runners"),
  budget: () => request<BudgetResponse>("/api/budget"),
  refreshBudget: () =>
    request<BudgetResponse>("/api/budget/refresh", { method: "POST", body: "{}" }),
  controlUnit: (unit: string, action: "start" | "stop" | "enable" | "disable") =>
    request<ControlResult>(`/api/units/${encodeURIComponent(unit)}/${action}`, {
      method: "POST",
      body: "{}",
    }),
  controlScope: (
    scope: string,
    action: "pause" | "resume" | "unpin" | "drain" | "target",
    body: Record<string, unknown> = {},
  ) =>
    request<ControlResult>(`/api/scopes/${encodeURIComponent(scope)}/${action}`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  reloadConfig: () =>
    request<ControlResult>("/api/config/reload", { method: "POST", body: "{}" }),
  daemonReload: () =>
    request<ControlResult>("/api/system/daemon-reload", {
      method: "POST",
      body: "{}",
    }),
  createRunner: (scope: string, name: string, labels: string[]) =>
    request<JobAccepted>("/api/runners", {
      method: "POST",
      body: JSON.stringify({ scope, name, labels }),
    }),
  activateRunner: (unit: string, scope: string, labels: string[] = []) =>
    request<JobAccepted>(`/api/runners/${encodeURIComponent(unit)}/activate`, {
      method: "POST",
      body: JSON.stringify({ scope, labels }),
    }),
  deactivateRunner: (unit: string) =>
    request<ControlResult>(`/api/runners/${encodeURIComponent(unit)}/deactivate`, {
      method: "POST",
      body: "{}",
    }),
  previewDiscard: (unit: string) =>
    request<{
      ok: boolean;
      action: string;
      unit: string;
      runner: string;
      confirm: string;
      confirmation_token: string;
      expires_in: number;
    }>(`/api/runners/${encodeURIComponent(unit)}/discard/preview`, {
      method: "POST",
      body: "{}",
    }),
  discardRunner: (unit: string, confirm: string, token: string) =>
    request<JobAccepted>(
      `/api/runners/${encodeURIComponent(unit)}?confirm=${encodeURIComponent(confirm)}&confirmation_token=${encodeURIComponent(token)}`,
      { method: "DELETE" },
    ),
  jobs: () => request<{ jobs: Job[] }>("/api/jobs"),
  cancelJob: (id: string) =>
    request<{ ok: boolean }>(`/api/jobs/${encodeURIComponent(id)}/cancel`, {
      method: "POST",
      body: "{}",
    }),
  keys: () => request<{ keys: ApiKey[] }>("/api/keys"),
  createKey: (payload: {
    name: string;
    scopes: string[];
    expires_days?: number;
    rate_limit?: number;
  }) =>
    request<ApiKeyCreated>("/api/keys", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  revokeKey: (id: string) =>
    request<{ ok: boolean; id: string; revoked: boolean }>(
      `/api/keys/${encodeURIComponent(id)}`,
      { method: "DELETE" },
    ),
  rotateKey: (id: string) =>
    request<ApiKeyCreated>(`/api/keys/${encodeURIComponent(id)}/rotate`, {
      method: "POST",
      body: "{}",
    }),
  audit: (limit = 100) =>
    request<{ entries: AuditEntry[] }>(`/api/audit?limit=${limit}`),
  clients: () => request<ClientsResponse>("/api/clients"),
  revokeClient: (id: string) =>
    request<{ ok: boolean; id: string; revoked: boolean }>(
      `/api/clients/${encodeURIComponent(id)}`,
      { method: "DELETE" },
    ),
  config: () => request<{ path: string; text: string }>("/api/config"),
  saveConfig: (text: string) =>
    request<{ ok: boolean; reload: unknown }>("/api/config", {
      method: "PUT",
      body: JSON.stringify({ text }),
    }),
  logs: (lines = 200) =>
    request<{ text: string; lines: number }>(`/api/logs?lines=${lines}`),
  setup: () => request<SetupResponse>("/api/setup"),
  saveSetup: (payload: SetupPayload) =>
    request<SetupSaveResponse>("/api/setup", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  ghAccounts: () => request<GhAccountsResponse>("/api/gh/accounts"),
};
