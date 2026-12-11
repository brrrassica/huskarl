import { useCallback, useEffect, useState } from "react";
import type { FormEvent } from "react";
import {
  api,
  ApiError,
  setCsrf,
  type Job,
  type Override,
  type RunnerRow,
  type ScopeConfig,
  type ScopeSnap,
  type StatusResponse,
} from "./api";

type UnitAction = "start" | "stop" | "enable" | "disable";
type ScopeAction = "pause" | "resume" | "drain" | "target";

function fmtDuration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

function fmtTime(epoch: number | null | undefined): string {
  if (!epoch) return "never";
  return new Date(epoch * 1000).toLocaleTimeString();
}

function runnerName(unit: string): string {
  const stem = unit.endsWith(".service") ? unit.slice(0, -".service".length) : unit;
  const parts = stem.split(".");
  return parts[parts.length - 1] ?? "";
}

function Metric({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="metric">
      <div className="metric-label">{label}</div>
      <div className="metric-value">{value}</div>
      {hint ? <div className="metric-hint">{hint}</div> : null}
    </div>
  );
}

function ScopeCard({
  scope,
  override,
  onUnit,
  onScope,
}: {
  scope: ScopeSnap;
  override?: Override;
  onUnit: (unit: string, action: UnitAction) => void;
  onScope: (scope: string, action: ScopeAction, body?: Record<string, unknown>) => void;
}) {
  const [pin, setPin] = useState("");
  const paused = override?.paused ?? scope.paused;
  const pinned = override?.pin ?? scope.pinned_target;
  const pinValue = Number(pin);
  const pinValid = pin !== "" && Number.isInteger(pinValue) && pinValue >= 0;

  return (
    <section className="card">
      <header className="card-head">
        <div>
          <h2>{scope.name}</h2>
          <div className="muted">
            {scope.kind}
            {scope.repo ? ` · ${scope.repo}` : ""} · {scope.running}/{scope.total_runners} up
          </div>
        </div>
        <div className="badges">
          <span className="badge">busy {scope.busy}</span>
          <span className="badge">q {scope.queued}</span>
          <span className="badge">run {scope.in_progress}</span>
          <span className={`badge ${scope.quiet_for === null ? "badge-active" : ""}`}>
            {scope.quiet_for === null ? "active" : `quiet ${fmtDuration(scope.quiet_for)}`}
          </span>
          {paused ? <span className="badge badge-warn">paused</span> : null}
          {pinned !== null && pinned !== undefined ? (
            <span className="badge badge-warn">pin {pinned}</span>
          ) : null}
        </div>
      </header>

      <div className="controls">
        <button className="small" onClick={() => onScope(scope.name, paused ? "resume" : "pause")}>
          {paused ? "Resume" : "Pause"}
        </button>
        <button className="small" onClick={() => onScope(scope.name, "drain")}>
          Drain now
        </button>
        <input
          className="pin-input"
          value={pin}
          onChange={(event) => setPin(event.target.value)}
          placeholder="target"
          inputMode="numeric"
          aria-label="Pin runner target"
        />
        <button
          className="small"
          disabled={!pinValid}
          onClick={() => onScope(scope.name, "target", { target: pinValue })}
        >
          Pin
        </button>
        {pinned !== null && pinned !== undefined ? (
          <button className="small" onClick={() => onScope(scope.name, "resume")}>
            Clear
          </button>
        ) : null}
      </div>

      {scope.poll_error ? <p className="error-line">poll error: {scope.poll_error}</p> : null}
      <table>
        <thead>
          <tr>
            <th>unit</th>
            <th>state</th>
            <th>up</th>
            <th>busy</th>
            <th>actions</th>
          </tr>
        </thead>
        <tbody>
          {scope.units.map((unit) => (
            <tr key={unit.unit}>
              <td className="mono">{unit.unit}</td>
              <td className="mono">{unit.state.join("/")}</td>
              <td>{unit.running ? "yes" : "no"}</td>
              <td>{unit.busy ? "yes" : "no"}</td>
              <td className="row-actions">
                {unit.running ? (
                  <button className="small" disabled={unit.busy} onClick={() => onUnit(unit.unit, "stop")}>
                    Stop
                  </button>
                ) : (
                  <button className="small" onClick={() => onUnit(unit.unit, "start")}>
                    Start
                  </button>
                )}
                <button className="small ghost" onClick={() => onUnit(unit.unit, "enable")}>
                  Enable
                </button>
                <button className="small ghost" onClick={() => onUnit(unit.unit, "disable")}>
                  Disable
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

function RunnerTable({
  rows,
  orphans,
  onActivate,
  onDeactivate,
  onDiscard,
}: {
  rows: RunnerRow[];
  orphans: string[];
  onActivate: (row: RunnerRow) => void;
  onDeactivate: (row: RunnerRow) => void;
  onDiscard: (row: RunnerRow) => void;
}) {
  return (
    <section className="card">
      <header className="card-head">
        <h2>Runner inventory</h2>
        <span className="muted">{rows.length} configured</span>
      </header>
      <table>
        <thead>
          <tr>
            <th>unit</th>
            <th>scope</th>
            <th>installed</th>
            <th>state</th>
            <th>up</th>
            <th>busy</th>
            <th>lifecycle</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.unit}>
              <td className="mono">{row.unit}</td>
              <td>{row.scope}</td>
              <td>{row.installed ? "yes" : "no"}</td>
              <td className="mono">{row.state.join("/")}</td>
              <td>{row.running ? "yes" : "no"}</td>
              <td>{row.busy ? "yes" : "no"}</td>
              <td className="row-actions">
                <button className="small" onClick={() => onActivate(row)}>
                  Activate
                </button>
                <button className="small ghost" onClick={() => onDeactivate(row)}>
                  Deactivate
                </button>
                <button className="small danger" onClick={() => onDiscard(row)}>
                  Discard
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {orphans.length > 0 ? (
        <p className="muted">
          Orphaned installed units (not in config): <span className="mono">{orphans.join(", ")}</span>
        </p>
      ) : null}
    </section>
  );
}

function CreateRunner({
  scopes,
  onCreate,
}: {
  scopes: ScopeConfig[];
  onCreate: (scope: string, name: string, labels: string[]) => void;
}) {
  const [scope, setScope] = useState(scopes[0]?.name ?? "");
  const [name, setName] = useState("");
  const [labels, setLabels] = useState("");

  useEffect(() => {
    if (!scope && scopes[0]) setScope(scopes[0].name);
  }, [scopes, scope]);

  function submit(event: FormEvent) {
    event.preventDefault();
    const parsed = labels
      .split(",")
      .map((label) => label.trim())
      .filter(Boolean);
    onCreate(scope, name.trim(), parsed);
    setName("");
  }

  return (
    <section className="card">
      <header className="card-head">
        <h2>Create runner</h2>
        <span className="muted">registers with GitHub and installs a systemd unit</span>
      </header>
      <form className="inline-form" onSubmit={submit}>
        <select value={scope} onChange={(event) => setScope(event.target.value)} aria-label="Scope">
          {scopes.map((entry) => (
            <option key={entry.name} value={entry.name}>
              {entry.name}
            </option>
          ))}
        </select>
        <input
          value={name}
          onChange={(event) => setName(event.target.value)}
          placeholder="runner name"
          pattern="[A-Za-z0-9._\-]+"
          maxLength={64}
          required
          aria-label="Runner name"
        />
        <input
          value={labels}
          onChange={(event) => setLabels(event.target.value)}
          placeholder="labels (comma separated)"
          aria-label="Runner labels"
        />
        <button type="submit" disabled={!scope || !name.trim()}>
          Create
        </button>
      </form>
    </section>
  );
}

function Jobs({ jobs, onCancel }: { jobs: Job[]; onCancel: (id: string) => void }) {
  if (jobs.length === 0) return null;
  return (
    <section className="card">
      <header className="card-head">
        <h2>Jobs</h2>
        <span className="muted">provisioning and discard run one at a time</span>
      </header>
      <table>
        <thead>
          <tr>
            <th>kind</th>
            <th>status</th>
            <th>progress</th>
            <th>actions</th>
          </tr>
        </thead>
        <tbody>
          {jobs.map((job) => {
            const latest = job.progress[job.progress.length - 1] ?? "";
            return (
              <tr key={job.id}>
                <td>{job.kind}</td>
                <td className={`job-${job.status}`}>{job.status}</td>
                <td className="muted">
                  {job.error || latest || (job.status === "ok" ? "done" : "")}
                </td>
                <td className="row-actions">
                  {job.status === "pending" || job.status === "running" ? (
                    <button className="small ghost" onClick={() => onCancel(job.id)}>
                      Cancel
                    </button>
                  ) : null}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </section>
  );
}

function ConfigEditor() {
  const [text, setText] = useState("");
  const [path, setPath] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const result = await api.config();
      setText(result.text);
      setPath(result.path);
      setMessage("");
    } catch (exc) {
      setMessage(exc instanceof Error ? exc.message : String(exc));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function save() {
    if (!window.confirm("Rewrite the live huskarl.toml with this text? A .bak is kept.")) return;
    setBusy(true);
    try {
      const result = await api.saveConfig(text);
      setMessage(result.ok ? "Saved and reloaded." : "Saved, but reload failed.");
    } catch (exc) {
      setMessage(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="card">
      <header className="card-head">
        <h2>Config</h2>
        <span className="muted mono">{path}</span>
      </header>
      <textarea
        className="config-editor"
        value={text}
        onChange={(event) => setText(event.target.value)}
        spellCheck={false}
        rows={18}
        aria-label="huskarl.toml"
      />
      <div className="controls">
        <button className="small" onClick={() => void save()} disabled={busy || !text.trim()}>
          {busy ? "Saving…" : "Save & reload"}
        </button>
        <button className="small ghost" onClick={() => void load()} disabled={busy}>
          Revert
        </button>
        {message ? <span className="muted">{message}</span> : null}
      </div>
    </section>
  );
}

function LogsView() {
  const [text, setText] = useState("");
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    try {
      const result = await api.logs(300);
      setText(result.text);
      setError("");
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <section className="card">
      <header className="card-head">
        <h2>Logs</h2>
        <button className="small ghost" onClick={() => void load()}>
          Refresh
        </button>
      </header>
      {error ? <p className="error-line">{error}</p> : null}
      <pre className="log-view">{text || (error ? "" : "No log output.")}</pre>
    </section>
  );
}

function Login({ onLogin }: { onLogin: (token: string) => Promise<void> }) {
  const [token, setToken] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      await onLogin(token);
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="login">
      <form className="card login-card" onSubmit={submit}>
        <h1>huskarl</h1>
        <p className="muted">Operator token required. Read it from the configured token file.</p>
        <label>
          Token
          <input
            type="password"
            value={token}
            onChange={(event) => setToken(event.target.value)}
            autoFocus
            autoComplete="current-password"
          />
        </label>
        {error ? <p className="error-line">{error}</p> : null}
        <button type="submit" disabled={busy || !token}>
          {busy ? "Checking…" : "Sign in"}
        </button>
      </form>
    </main>
  );
}

export default function App() {
  const [checking, setChecking] = useState(true);
  const [authed, setAuthed] = useState(false);
  const [status, setStatus] = useState<StatusResponse | null>(null);
  const [runners, setRunners] = useState<RunnerRow[]>([]);
  const [orphans, setOrphans] = useState<string[]>([]);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [error, setError] = useState("");
  const [now, setNow] = useState(() => Date.now() / 1000);

  useEffect(() => {
    api
      .session()
      .then((session) => {
        setCsrf(session.csrf);
        setAuthed(true);
      })
      .catch(() => {
        /* not signed in yet */
      })
      .finally(() => setChecking(false));
  }, []);

  const refresh = useCallback(async () => {
    try {
      const [nextStatus, nextRunners, nextJobs] = await Promise.all([
        api.status(),
        api.runners(),
        api.jobs(),
      ]);
      setStatus(nextStatus);
      setRunners(nextRunners.configured);
      setOrphans(nextRunners.orphans);
      setJobs(nextJobs.jobs);
      setError("");
    } catch (exc) {
      if (exc instanceof ApiError && exc.status === 401) {
        setAuthed(false);
      } else {
        setError(exc instanceof Error ? exc.message : String(exc));
      }
    }
  }, []);

  useEffect(() => {
    if (!authed) return;
    void refresh();
    const timer = window.setInterval(() => {
      void refresh();
      setNow(Date.now() / 1000);
    }, 5000);
    return () => window.clearInterval(timer);
  }, [authed, refresh]);

  async function login(token: string) {
    const result = await api.login(token);
    setCsrf(result.csrf);
    setAuthed(true);
  }

  async function logout() {
    try {
      await api.logout();
    } catch {
      /* session may already be gone */
    }
    setCsrf(null);
    setAuthed(false);
    setStatus(null);
    setRunners([]);
    setOrphans([]);
    setJobs([]);
  }

  async function runControl(fn: () => Promise<unknown>) {
    try {
      await fn();
      await refresh();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    }
  }

  function onUnit(unit: string, action: UnitAction) {
    if (action === "stop" && !window.confirm(`Stop ${unit}?`)) return;
    void runControl(() => api.controlUnit(unit, action));
  }

  function onScope(scope: string, action: ScopeAction, body?: Record<string, unknown>) {
    void runControl(() => api.controlScope(scope, action, body));
  }

  function onCreate(scope: string, name: string, labels: string[]) {
    void runControl(() => api.createRunner(scope, name, labels));
  }

  function onActivate(row: RunnerRow) {
    void runControl(() => api.activateRunner(row.unit, row.scope));
  }

  function onDeactivate(row: RunnerRow) {
    if (!window.confirm(`Stop and disable ${row.unit}? It stays registered.`)) return;
    void runControl(() => api.deactivateRunner(row.unit));
  }

  function onDiscard(row: RunnerRow) {
    const name = runnerName(row.unit);
    const typed = window.prompt(
      `This permanently deregisters and deletes runner "${name}".\nType the runner name to confirm:`,
    );
    if (typed !== name) return;
    void runControl(() => api.discardRunner(row.unit, typed));
  }

  if (checking) {
    return <main className="login"><p className="muted">Loading…</p></main>;
  }
  if (!authed) {
    return <Login onLogin={login} />;
  }

  const daemon = status?.daemon;
  const overrides = daemon?.overrides ?? {};
  const last = daemon?.last_tick ?? null;
  const scopes = last?.scopes ?? [];
  const totals = scopes.reduce(
    (acc, scope) => ({
      running: acc.running + scope.running,
      busy: acc.busy + scope.busy,
      queued: acc.queued + scope.queued,
      inProgress: acc.inProgress + scope.in_progress,
    }),
    { running: 0, busy: 0, queued: 0, inProgress: 0 },
  );
  const budget = last?.budget;
  const budgetPct = budget && budget.limit ? Math.round((budget.remaining / budget.limit) * 100) : null;

  return (
    <div className="app">
      <header className="topbar">
        <div>
          <h1>huskarl</h1>
          <span className="muted">
            {status ? `${status.web.bind.join(", ")}:${status.web.port}` : ""}
            {daemon?.dry_run ? " · dry run" : ""}
            {last ? ` · tick ${fmtDuration(now - last.at)} ago` : " · waiting for first tick"}
          </span>
        </div>
        <button className="ghost" onClick={() => void logout()}>
          Sign out
        </button>
      </header>

      {error ? <p className="error-line">{error}</p> : null}

      <section className="metrics">
        <Metric label="Runners up" value={String(totals.running)} hint={`cap ${daemon?.global_max_busy ?? "?"}`} />
        <Metric label="Busy" value={String(totals.busy)} />
        <Metric label="Queued" value={String(totals.queued)} />
        <Metric label="In progress" value={String(totals.inProgress)} />
        <Metric
          label="API budget"
          value={budget && budget.limit ? `${budget.remaining}/${budget.limit}` : "unknown"}
          hint={budgetPct !== null ? `${budgetPct}% left` : undefined}
        />
        <Metric
          label="Mem available"
          value={last ? `${last.mem_available_mib} MiB` : "unknown"}
          hint={last?.swap_free_pct != null ? `swap free ${last.swap_free_pct.toFixed(1)}%` : undefined}
        />
      </section>

      {last ? (
        <section className="card">
          <header className="card-head">
            <h2>Plan</h2>
            <span className="muted">
              {last.plan.actions.length} action{last.plan.actions.length === 1 ? "" : "s"} · last tick {fmtTime(last.at)}
            </span>
          </header>
          {last.plan.actions.length === 0 ? (
            <p className="muted">No actions this pass.</p>
          ) : (
            <ul className="actions">
              {last.plan.actions.map((action) => (
                <li key={`${action.verb}-${action.unit}`}>
                  <span className={`verb verb-${action.verb}`}>{action.verb}</span>
                  <span className="mono">{action.unit}</span>
                  <span className="muted">({action.scope})</span>
                </li>
              ))}
            </ul>
          )}
          {Object.keys(last.plan.notes).length > 0 ? (
            <ul className="notes">
              {Object.entries(last.plan.notes).map(([scope, note]) => (
                <li key={scope}>
                  <span className="mono">{scope}</span>: {note}
                </li>
              ))}
            </ul>
          ) : null}
        </section>
      ) : (
        <section className="card">
          <h2>Waiting for the first reconcile pass</h2>
          <p className="muted">
            The daemon is running but has not completed a tick yet. This page refreshes every 5 seconds.
          </p>
        </section>
      )}

      {scopes.map((scope) => (
        <ScopeCard
          key={scope.name}
          scope={scope}
          override={overrides[scope.name]}
          onUnit={onUnit}
          onScope={onScope}
        />
      ))}

      <CreateRunner scopes={daemon?.scopes ?? []} onCreate={onCreate} />

      <RunnerTable
        rows={runners}
        orphans={orphans}
        onActivate={onActivate}
        onDeactivate={onDeactivate}
        onDiscard={onDiscard}
      />

      <Jobs jobs={jobs} onCancel={(id) => void runControl(() => api.cancelJob(id))} />

      <ConfigEditor />

      <LogsView />

      <section className="card">
        <header className="card-head">
          <h2>System</h2>
          <span className="muted">mutations are executed by the daemon</span>
        </header>
        <div className="controls">
          <button className="small" onClick={() => void runControl(() => api.reloadConfig())}>
            Reload config
          </button>
          <button className="small ghost" onClick={() => void runControl(() => api.daemonReload())}>
            Daemon reload
          </button>
        </div>
      </section>
    </div>
  );
}
