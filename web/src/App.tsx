import { useCallback, useEffect, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import {
  api,
  ApiError,
  setCsrf,
  type Job,
  type Override,
  type Plan,
  type RunnerRow,
  type ScopeConfig,
  type ScopeSnap,
  type SetupResponse,
  type StatusResponse,
  type ThermalReading,
} from "./api";
import { Icon } from "./icons";
import type { IconName } from "./icons";
import SetupWizard from "./SetupWizard";
import Access from "./Access";
import AuditView from "./AuditView";

type UnitAction = "start" | "stop" | "enable" | "disable";
type ScopeAction = "pause" | "resume" | "unpin" | "drain" | "target";

const VIEWS = [
  "overview",
  "runners",
  "jobs",
  "config",
  "logs",
  "access",
  "audit",
  "settings",
] as const;
type View = (typeof VIEWS)[number];

const NAV: { label: string; items: { id: View; label: string; icon: IconName }[] }[] = [
  { label: "Monitor", items: [{ id: "overview", label: "Overview", icon: "dashboard" }] },
  {
    label: "Operations",
    items: [
      { id: "runners", label: "Runners", icon: "runners" },
      { id: "jobs", label: "Jobs", icon: "jobs" },
    ],
  },
  {
    label: "System",
    items: [
      { id: "config", label: "Configuration", icon: "config" },
      { id: "logs", label: "Logs", icon: "logs" },
      { id: "audit", label: "Audit", icon: "jobs" },
      { id: "access", label: "Access", icon: "shield" },
      { id: "settings", label: "Settings", icon: "settings" },
    ],
  },
];

const TITLES: Record<View, { title: string; subtitle: string }> = {
  overview: { title: "Overview", subtitle: "Fleet health, plan and per-scope governor state." },
  runners: { title: "Runners", subtitle: "Create, activate and retire runners on this host." },
  jobs: { title: "Jobs", subtitle: "Provisioning and discard jobs, one at a time." },
  config: { title: "Configuration", subtitle: "Edit huskarl.toml and reload the daemon." },
  logs: { title: "Logs", subtitle: "Recent daemon output from the journal." },
  access: { title: "Access", subtitle: "API keys, listening address and connected clients." },
  audit: { title: "Audit log", subtitle: "Recent authenticated actions and their callers." },
  settings: { title: "Settings", subtitle: "Connection, GitHub identity and setup." },
};

function fmtDuration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

function fmtMib(mib: number): string {
  if (mib >= 1024) return `${(mib / 1024).toFixed(1)} GiB`;
  return `${mib} MiB`;
}

function fmtTemps(readings?: ThermalReading[]): string {
  return (readings ?? [])
    .map((reading) => `${reading.name} ${reading.temp_c.toFixed(0)}°C`)
    .join(" · ");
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

function readView(): View {
  const raw = window.location.hash.replace(/^#\/?/, "");
  return (VIEWS as readonly string[]).includes(raw) ? (raw as View) : "overview";
}

function useHashView(): [View, (view: View) => void] {
  const [view, setView] = useState<View>(readView);
  useEffect(() => {
    const onHash = () => setView(readView());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);
  const go = useCallback((next: View) => {
    window.location.hash = `#/${next}`;
    setView(next);
  }, []);
  return [view, go];
}

function Metric({
  label,
  value,
  hint,
  tip,
  icon,
  action,
}: {
  label: string;
  value: string;
  hint?: string;
  tip?: string;
  icon?: IconName;
  action?: ReactNode;
}) {
  return (
    <div
      className="metric"
      data-tip={tip || undefined}
      tabIndex={tip ? 0 : undefined}
    >
      <div className="metric-top">
        <span className="metric-label">{label}</span>
        <span className="metric-tools">
          {action}
          {icon ? <span className="metric-icon"><Icon name={icon} size={16} /></span> : null}
        </span>
      </div>
      <div className="metric-value">{value}</div>
      {hint ? <div className="metric-hint">{hint}</div> : null}
    </div>
  );
}

function EmptyState({
  icon,
  title,
  children,
}: {
  icon: IconName;
  title: string;
  children?: ReactNode;
}) {
  return (
    <div className="empty">
      <span className="empty-icon"><Icon name={icon} size={26} /></span>
      <h3>{title}</h3>
      {children ? <p className="muted">{children}</p> : null}
    </div>
  );
}

/** Active scopes first, everything else alphabetically. */
function sortScopes(scopes: ScopeSnap[]): ScopeSnap[] {
  return [...scopes].sort((a, b) => {
    const aActive = a.quiet_for === null;
    const bActive = b.quiet_for === null;
    if (aActive !== bActive) return aActive ? -1 : 1;
    return a.name.localeCompare(b.name);
  });
}

/** Running/busy runners first, everything else alphabetically. */
function sortUnits(units: ScopeSnap["units"]): ScopeSnap["units"] {
  return [...units].sort((a, b) => {
    const aActive = a.running || a.busy;
    const bActive = b.running || b.busy;
    if (aActive !== bActive) return aActive ? -1 : 1;
    return a.unit.localeCompare(b.unit, undefined, { numeric: true });
  });
}

function PlanCard({ plan, at }: { plan: Plan; at: number }) {
  const shown = plan.actions.slice(0, 20);
  const wanted = Object.entries(plan.want);
  const notes = Object.entries(plan.notes);
  return (
    <section className="card">
      <header className="card-head">
        <div>
          <h2>Last plan</h2>
          <span className="muted">
            {fmtTime(at)} · {plan.actions.length} action{plan.actions.length === 1 ? "" : "s"}
          </span>
        </div>
        {wanted.length ? (
          <div className="badges">
            {wanted.map(([scope, count]) => (
              <span key={scope} className="badge">{scope} → {count}</span>
            ))}
          </div>
        ) : null}
      </header>
      {plan.actions.length === 0 ? (
        <p className="muted">Nothing to change; the fleet matches the target.</p>
      ) : (
        <ul className="plan-list">
          {shown.map((action, index) => (
            <li key={`${action.verb}-${action.unit}-${index}`}>
              <span className={`badge ${action.verb === "stop" ? "badge-warn" : "badge-active"}`}>
                {action.verb}
              </span>
              <span className="mono">{action.unit}</span>
              <span className="muted">{action.scope}</span>
            </li>
          ))}
          {plan.actions.length > shown.length ? (
            <li className="muted">…and {plan.actions.length - shown.length} more</li>
          ) : null}
        </ul>
      )}
      {notes.length ? (
        <div className="plan-notes">
          {notes.map(([scope, note]) => (
            <p key={scope} className="muted"><strong>{scope}</strong>: {note}</p>
          ))}
        </div>
      ) : null}
    </section>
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
  const pinValid =
    pin !== "" &&
    Number.isInteger(pinValue) &&
    pinValue >= 0 &&
    pinValue <= scope.total_runners;

  return (
    <section className="card">
      <header className="card-head">
        <div className="card-title">
          <span className="scope-mark">{scope.name.slice(0, 1).toUpperCase()}</span>
          <div>
            <h2>{scope.name}</h2>
            <div className="muted">
              {scope.kind}
              {scope.repo ? ` · ${scope.repo}` : ""} · {scope.running}/{scope.total_runners} up
            </div>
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
        <button className="small ghost" onClick={() => onScope(scope.name, "drain")}>
          Drain now
        </button>
        <input
          className="pin-input"
          value={pin}
          onChange={(event) => setPin(event.target.value)}
          placeholder="target"
          inputMode="numeric"
          max={scope.total_runners}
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
          <button className="small ghost" onClick={() => onScope(scope.name, "unpin")}>
            Clear
          </button>
        ) : null}
      </div>

      {scope.poll_error ? <p className="error-line">poll error: {scope.poll_error}</p> : null}
      <div className="table-wrap">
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
            {sortUnits(scope.units).map((unit) => (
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
            {scope.units.length === 0 ? (
              <tr>
                <td colSpan={5} className="muted">No units in this scope.</td>
              </tr>
            ) : null}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function OrphanTable({
  orphans,
  scopes,
  onAdopt,
  onDiscard,
}: {
  orphans: string[];
  scopes: ScopeConfig[];
  onAdopt: (unit: string, scope: string) => void;
  onDiscard: (unit: string) => void;
}) {
  const [targets, setTargets] = useState<Record<string, string>>({});
  if (orphans.length === 0) return null;
  return (
    <section className="card">
      <header className="card-head">
        <div>
          <h2>Orphaned runners</h2>
          <span className="muted">
            Installed units that are not in any scope. Adopt one into its matching
            scope, or discard it if it is no longer wanted.
          </span>
        </div>
      </header>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>unit</th>
              <th>adopt into</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {orphans.map((unit) => {
              const target = targets[unit] ?? scopes[0]?.name ?? "";
              return (
                <tr key={unit}>
                  <td className="mono">{unit}</td>
                  <td>
                    {scopes.length === 0 ? (
                      <span className="muted">No scopes configured</span>
                    ) : (
                      <select
                        value={target}
                        onChange={(event) =>
                          setTargets({ ...targets, [unit]: event.target.value })
                        }
                        aria-label={`Scope for ${unit}`}
                      >
                        {scopes.map((entry) => (
                          <option key={entry.name} value={entry.name}>
                            {entry.name}
                          </option>
                        ))}
                      </select>
                    )}
                  </td>
                  <td className="row-actions">
                    <button
                      className="small"
                      disabled={!target}
                      onClick={() => onAdopt(unit, target)}
                    >
                      Adopt
                    </button>
                    <button
                      className="small danger"
                      onClick={() => onDiscard(unit)}
                    >
                      Discard
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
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
  onDiscard: (unit: string) => void;
}) {
  return (
    <section className="card">
      <header className="card-head">
        <div>
          <h2>Runner inventory</h2>
          <span className="muted">{rows.length} configured · {orphans.length} orphaned</span>
        </div>
      </header>
      {rows.length === 0 ? (
        <EmptyState icon="runners" title="No runners yet">
          Create one above, or add a scope in Configuration first.
        </EmptyState>
      ) : (
        <div className="table-wrap">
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
                    <button
                      className="small danger"
                      disabled={row.busy}
                      title={row.busy ? "Runner is busy; wait for the job to finish" : undefined}
                      onClick={() => onDiscard(row.unit)}
                    >
                      Discard
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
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
        <div>
          <h2>Create runner</h2>
          <span className="muted">Registers with GitHub and installs a systemd unit.</span>
        </div>
        <span className="badge"><Icon name="shield" size={13} /> audited</span>
      </header>
      {scopes.length === 0 ? (
        <EmptyState icon="config" title="No scopes configured">
          Add a scope in Configuration before creating runners.
        </EmptyState>
      ) : (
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
            <Icon name="plus" size={15} /> Create
          </button>
        </form>
      )}
    </section>
  );
}

function Jobs({ jobs, now, onCancel }: { jobs: Job[]; now: number; onCancel: (id: string) => void }) {
  return (
    <section className="card">
      <header className="card-head">
        <div>
          <h2>Jobs</h2>
          <span className="muted">Provisioning and discard run one at a time.</span>
        </div>
      </header>
      {jobs.length === 0 ? (
        <EmptyState icon="jobs" title="No jobs yet">
          Create or discard a runner to see progress here.
        </EmptyState>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>kind</th>
                <th>status</th>
                <th>requested / started / finished</th>
                <th>duration</th>
                <th>progress</th>
                <th>actions</th>
              </tr>
            </thead>
            <tbody>
              {jobs.map((job) => {
                const latest = job.progress[job.progress.length - 1] ?? "";
                const elapsed =
                  (job.finished ?? now) - (job.started ?? job.created);
                return (
                  <tr key={job.id}>
                    <td>{job.kind}</td>
                    <td className={`job-${job.status}`}>{job.status}</td>
                    <td className="muted job-timing">
                      <div>req {fmtTime(job.created)}</div>
                      <div>start {job.started ? fmtTime(job.started) : "—"}</div>
                      <div>end {job.finished ? fmtTime(job.finished) : "—"}</div>
                    </td>
                    <td className="muted">
                      {job.status === "pending" ? "—" : fmtDuration(elapsed)}
                    </td>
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
        </div>
      )}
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
        <div>
          <h2>huskarl.toml</h2>
          <span className="muted mono">{path}</span>
        </div>
        <span className="badge">validated before save</span>
      </header>
      <textarea
        className="config-editor"
        value={text}
        onChange={(event) => setText(event.target.value)}
        spellCheck={false}
        rows={20}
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
  const [live, setLive] = useState(true);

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

  useEffect(() => {
    if (!live) return;
    const timer = window.setInterval(() => void load(), 5000);
    return () => window.clearInterval(timer);
  }, [live, load]);

  return (
    <section className="card">
      <header className="card-head">
        <div>
          <h2>Daemon log</h2>
          <span className="muted">journalctl -u huskarl · last 300 lines</span>
        </div>
        <div className="controls log-tools">
          <label className="live-toggle">
            <input
              type="checkbox"
              checked={live}
              onChange={(event) => setLive(event.target.checked)}
            />
            Live
          </label>
          <button className="small ghost" onClick={() => void load()}>
            <Icon name="refresh" size={14} /> Refresh
          </button>
        </div>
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
      <div className="login-glow" aria-hidden="true" />
      <form className="card login-card" onSubmit={submit}>
        <div className="login-brand">
          <img className="brand-mark" src="/huskarl.png" alt="" />
          <div>
            <h1>Huskarl</h1>
            <p className="muted">Self-hosted GitHub Actions runner control.</p>
          </div>
        </div>
        <label className="field">
          <span>Operator token</span>
          <input
            type="password"
            value={token}
            onChange={(event) => setToken(event.target.value)}
            autoFocus
            autoComplete="current-password"
            placeholder="Read it from the configured token file"
          />
        </label>
        {error ? <p className="error-line">{error}</p> : null}
        <button type="submit" disabled={busy || !token}>
          {busy ? "Checking…" : "Sign in"} <Icon name="arrow-right" size={15} />
        </button>
        <p className="hint">The token is created on first start in the configured token file.</p>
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
  const [setup, setSetup] = useState<SetupResponse | null>(null);
  const [showWizard, setShowWizard] = useState(false);
  const [pollError, setPollError] = useState("");
  const [actionError, setActionError] = useState("");
  const [now, setNow] = useState(() => Date.now() / 1000);
  const [view, go] = useHashView();
  const [collapsed, setCollapsed] = useState(
    () => window.localStorage.getItem("huskarl.sidebar") === "collapsed",
  );
  const [drawer, setDrawer] = useState(false);
  const [budgetBusy, setBudgetBusy] = useState(false);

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
      setPollError("");
    } catch (exc) {
      if (exc instanceof ApiError && exc.status === 401) {
        setAuthed(false);
      } else {
        setPollError(exc instanceof Error ? exc.message : String(exc));
      }
    }
  }, []);

  const loadSetup = useCallback(async () => {
    try {
      const next = await api.setup();
      setSetup(next);
      if (!next.configured) setShowWizard(true);
    } catch (exc) {
      setPollError(exc instanceof Error ? exc.message : String(exc));
    }
  }, []);

  useEffect(() => {
    if (!authed) return;
    void loadSetup();
  }, [authed, loadSetup]);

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
    setSetup(null);
    setShowWizard(false);
  }

  async function runControl(fn: () => Promise<unknown>) {
    try {
      await fn();
      setActionError("");
      await refresh();
    } catch (exc) {
      setActionError(exc instanceof Error ? exc.message : String(exc));
    }
  }

  async function refreshBudget() {
    setBudgetBusy(true);
    try {
      // The endpoint only answers once GitHub has replied, and the daemon has
      // published that value, so the reload below cannot show a stale number.
      await api.refreshBudget();
      await refresh();
      setActionError("");
    } catch (exc) {
      setActionError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setBudgetBusy(false);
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
    go("jobs");
  }

  function onActivate(row: RunnerRow) {
    void runControl(() => api.activateRunner(row.unit, row.scope));
  }

  function onAdopt(unit: string, scope: string) {
    void runControl(() => api.activateRunner(unit, scope));
  }

  function onDeactivate(row: RunnerRow) {
    if (!window.confirm(`Stop and disable ${row.unit}? It stays registered.`)) return;
    void runControl(() => api.deactivateRunner(row.unit));
  }

  function onDiscard(unit: string) {
    const name = runnerName(unit);
    const typed = window.prompt(
      `This permanently deregisters and deletes runner "${name}".\nType the runner name to confirm:`,
    );
    if (typed !== name) return;
    void runControl(async () => {
      const preview = await api.previewDiscard(unit);
      return api.discardRunner(unit, typed, preview.confirmation_token);
    });
  }

  function toggleSidebar() {
    if (window.matchMedia("(max-width: 900px)").matches) {
      setDrawer((value) => !value);
      return;
    }
    setCollapsed((value) => {
      const next = !value;
      window.localStorage.setItem("huskarl.sidebar", next ? "collapsed" : "expanded");
      return next;
    });
  }

  function navigate(next: View) {
    go(next);
    setDrawer(false);
  }

  if (checking) {
    return (
      <main className="login">
        <p className="muted">Loading…</p>
      </main>
    );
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
  const cap = daemon?.global_max_busy ?? "?";
  const planTip = last
    ? [
        `Sum of running runner units across every scope. Global cap: ${cap}.`,
        `Last plan at ${fmtTime(last.at)}: ${last.plan.actions.length} action${last.plan.actions.length === 1 ? "" : "s"}.`,
        Object.keys(last.plan.want).length
          ? `Wanted runners: ${Object.entries(last.plan.want).map(([scope, n]) => `${scope} ${n}`).join(", ")}.`
          : "",
        ...Object.entries(last.plan.notes).map(([scope, note]) => `${scope}: ${note}`),
      ]
        .filter(Boolean)
        .join("\n")
    : "Sum of running runner units across every scope.";
  const activeJobs = jobs.filter((job) => job.status === "pending" || job.status === "running").length;
  const heading = TITLES[view];

  return (
    <div className={`shell ${collapsed ? "sidebar-collapsed" : ""}`}>
      <div
        className={`scrim ${drawer ? "show" : ""}`}
        onClick={() => setDrawer(false)}
        aria-hidden="true"
      />
      <aside className={`sidebar ${drawer ? "drawer-open" : ""}`}>
        <div className="sidebar-head">
          <button className="brand" onClick={() => navigate("overview")} title="Huskarl">
            <img className="brand-mark" src="/huskarl.png" alt="" />
            <span className="brand-text">
              <span className="brand-title">
                <strong>Huskarl</strong>
                {status ? <span className="brand-version">v{status.version}</span> : null}
              </span>
              <small>runner control</small>
            </span>
          </button>
          <button className="icon-btn sidebar-toggle" onClick={toggleSidebar} title="Toggle sidebar">
            <Icon name={collapsed ? "chevron" : "menu"} size={17} />
          </button>
        </div>

        <nav className="nav">
          {NAV.map((group) => (
            <div className="nav-group" key={group.label}>
              <div className="nav-group-label">{group.label}</div>
              {group.items.map((item) => (
                <button
                  key={item.id}
                  className={`nav-item ${view === item.id ? "active" : ""}`}
                  onClick={() => navigate(item.id)}
                  title={item.label}
                >
                  <Icon name={item.icon} />
                  <span className="nav-label">{item.label}</span>
                  {item.id === "jobs" && activeJobs > 0 ? (
                    <span className="nav-badge">{activeJobs}</span>
                  ) : null}
                </button>
              ))}
            </div>
          ))}
        </nav>

        <div className="sidebar-foot">
          <div className="conn">
            <span className={`dot ${last ? "dot-ok" : ""}`} />
            <span className="nav-label">
              {status ? `${status.web.bind.join(", ")}:${status.web.port}` : "connecting…"}
            </span>
          </div>
          <button className="nav-item" onClick={() => void logout()} title="Sign out">
            <Icon name="logout" />
            <span className="nav-label">Sign out</span>
          </button>
        </div>
      </aside>

      <main className="main">
        <header className="main-head">
          <div className="head-left">
            <button className="icon-btn mobile-menu" onClick={() => setDrawer(true)} title="Menu">
              <Icon name="menu" />
            </button>
            <div>
              <h1>{heading.title}</h1>
              <p className="muted">{heading.subtitle}</p>
            </div>
          </div>
          <div className="head-actions">
            {daemon?.dry_run ? <span className="badge badge-warn">dry run</span> : null}
            <span className="badge">
              {last ? `tick ${fmtDuration(now - last.at)} ago` : "waiting for first tick"}
            </span>
            <button className="ghost small" onClick={() => void refresh()}>
              <Icon name="refresh" size={15} /> Refresh
            </button>
          </div>
        </header>

        {actionError ? (
          <p className="error-line row">
            <span>{actionError}</span>
            <button className="small ghost" onClick={() => setActionError("")}>
              Dismiss
            </button>
          </p>
        ) : pollError ? (
          <p className="error-line">{pollError}</p>
        ) : null}

        {view === "overview" ? (
          <div className="view">
            <section className="metrics">
              <Metric
                label="Runners up"
                value={String(totals.running)}
                hint={`${totals.running === 0 ? "none running · " : ""}cap ${cap}`}
                tip={planTip}
                icon="runners"
              />
              <Metric
                label="Busy"
                value={String(totals.busy)}
                hint={totals.busy === 0 ? "No busy runners" : undefined}
                tip={`Runners currently executing a job, summed across all scopes.${totals.busy === 0 ? "\nNo busy runners." : ""}`}
                icon="spark"
              />
              <Metric
                label="Queued"
                value={String(totals.queued)}
                hint={totals.queued === 0 ? "None queued" : undefined}
                tip={`Jobs waiting for a free runner across every watched repo.${totals.queued === 0 ? "\nNone queued." : ""}`}
                icon="jobs"
              />
              <Metric
                label="In progress"
                value={String(totals.inProgress)}
                hint={totals.inProgress === 0 ? "None in progress" : undefined}
                tip={`Jobs currently running across every watched repo.${totals.inProgress === 0 ? "\nNone in progress." : ""}`}
                icon="jobs"
              />
              <Metric
                label="GitHub API budget"
                value={budget && budget.limit ? `${budget.remaining}/${budget.limit}` : "unknown"}
                hint={budgetPct !== null ? `${budgetPct}% left` : undefined}
                tip={`GitHub API requests left in the current rate-limit window.${
                  budget && budget.limit ? `\n${budget.remaining} of ${budget.limit} remaining.` : "\nWaiting for the first GitHub response."
                }`}
                action={
                  <button
                    className={`icon-btn metric-action${budgetBusy ? " spinning" : ""}`}
                    onClick={() => void refreshBudget()}
                    disabled={budgetBusy}
                    title="Refresh GitHub API budget"
                    aria-label="Refresh GitHub API budget"
                  >
                    <Icon name="refresh" size={13} />
                  </button>
                }
              />
              <Metric
                label="CPU usage"
                value={last?.cpu_usage_pct != null ? `${last.cpu_usage_pct.toFixed(0)}%` : "unknown"}
                hint="host-wide"
                tip={`Host-wide CPU utilisation since the previous sample, averaged across all cores (from /proc/stat).${
                  last?.thermals?.cpu?.length
                    ? `\nCPU temperatures (average per physical CPU): ${fmtTemps(last.thermals.cpu)}.`
                    : ""
                }`}
                icon="spark"
              />
              <Metric
                label="Mem available"
                value={last ? `${last.mem_available_mib} MiB` : "unknown"}
                hint={last?.swap_free_pct != null ? `swap free ${last.swap_free_pct.toFixed(1)}%` : undefined}
                tip={`Host MemAvailable. Huskarl stops scaling a scope up when free memory drops below the configured memory guard.${
                  last
                    ? `\nTotal RAM: ${fmtMib(last.mem_total_mib)}. GitHub runners: ${fmtMib(last.runner_rss_mib)} across ${last.runner_processes} process${last.runner_processes === 1 ? "" : "es"}.`
                    : ""
                }${
                  last?.thermals?.ram?.length
                    ? `\nRAM temperatures: ${fmtTemps(last.thermals.ram)}.`
                    : ""
                }`}
                icon="server"
              />
              <Metric
                label="Disk available"
                value={
                  last
                    ? last.disk_total_mib
                      ? `${(last.disk_available_mib / 1024).toFixed(1)} GiB`
                      : "unknown"
                    : "unknown"
                }
                hint={
                  last?.disk_free_pct != null
                    ? `${last.disk_free_pct.toFixed(0)}% free · ${last.disk_mount}`
                    : undefined
                }
                tip={`Free space on the filesystem holding ${last?.disk_mount ?? "/home"} (${last?.disk_mount === "/" ? "root, since /home is not a separate partition" : "the home partition when it is separate"}). Runners and state live there, so this is the space that matters.${
                  last
                    ? `\nTotal: ${fmtMib(last.disk_total_mib)}. GitHub runners: ${fmtMib(last.runner_disk_mib)}.`
                    : ""
                }${
                  last?.thermals?.disks?.length
                    ? `\nDisk temperatures (hottest zone per disk): ${fmtTemps(last.thermals.disks)}.`
                    : ""
                }`}
                icon="server"
              />
            </section>

            {last ? <PlanCard plan={last.plan} at={last.at} /> : null}

            {!last ? (
              <section className="card">
                <EmptyState icon="spark" title="Waiting for the first reconcile pass">
                  The daemon is running but has not completed a tick yet. This page refreshes every 5 seconds.
                </EmptyState>
              </section>
            ) : null}

            {scopes.length === 0 ? (
              <section className="card">
                <EmptyState icon="config" title="No scopes in the last tick">
                  Add a scope in Configuration to start managing runners.
                </EmptyState>
              </section>
            ) : (
              sortScopes(scopes).map((scope) => (
                <ScopeCard
                  key={scope.name}
                  scope={scope}
                  override={overrides[scope.name]}
                  onUnit={onUnit}
                  onScope={onScope}
                />
              ))
            )}
          </div>
        ) : null}

        {view === "runners" ? (
          <div className="view">
            <CreateRunner scopes={daemon?.scopes ?? []} onCreate={onCreate} />
            <RunnerTable
              rows={runners}
              orphans={orphans}
              onActivate={onActivate}
              onDeactivate={onDeactivate}
              onDiscard={onDiscard}
            />
            <OrphanTable
              orphans={orphans}
              scopes={daemon?.scopes ?? []}
              onAdopt={onAdopt}
              onDiscard={onDiscard}
            />
            <Jobs jobs={jobs.slice(0, 5)} now={now} onCancel={(id) => void runControl(() => api.cancelJob(id))} />
          </div>
        ) : null}

        {view === "jobs" ? (
          <div className="view">
            <Jobs jobs={jobs} now={now} onCancel={(id) => void runControl(() => api.cancelJob(id))} />
          </div>
        ) : null}

        {view === "config" ? (
          <div className="view">
            <ConfigEditor />
            <section className="card">
              <header className="card-head">
                <div>
                  <h2>System actions</h2>
                  <span className="muted">Mutations are executed by the daemon between passes.</span>
                </div>
              </header>
              <div className="controls">
                <button className="small" onClick={() => void runControl(() => api.reloadConfig())}>
                  <Icon name="refresh" size={14} /> Reload config
                </button>
                <button className="small ghost" onClick={() => void runControl(() => api.daemonReload())}>
                  Daemon reload
                </button>
              </div>
            </section>
          </div>
        ) : null}

        {view === "logs" ? (
          <div className="view">
            <LogsView />
          </div>
        ) : null}

        {view === "access" ? (
          <Access
            setup={setup}
            onSaved={() => {
              void loadSetup();
              void refresh();
            }}
          />
        ) : null}

        {view === "audit" ? (
          <div className="view">
            <AuditView />
          </div>
        ) : null}

        {view === "settings" ? (
          <div className="view">
            <section className="card">
              <header className="card-head">
                <div>
                  <h2>Setup</h2>
                  <span className="muted">First-run choices, editable at any time.</span>
                </div>
                <button className="small" onClick={() => setShowWizard(true)}>
                  <Icon name="spark" size={14} /> Run setup wizard
                </button>
              </header>
              {setup ? (
                <dl className="settings-grid">
                  <dt>GitHub host</dt><dd>{setup.gh_host}</dd>
                  <dt>GitHub account</dt><dd>{setup.gh_account || "not set"}</dd>
                  <dt>gh config dir</dt><dd>{setup.gh_config_dir || "daemon default"}</dd>
                  <dt>Listen</dt><dd>{setup.bind.join(", ")}:{setup.port}</dd>
                  <dt>Runner directory</dt><dd className="mono">{setup.runner_root}</dd>
                  <dt>Runner user</dt><dd>{setup.runner_user}</dd>
                  <dt>Runner version</dt><dd>{setup.runner_version || "latest"}</dd>
                  <dt>Token file</dt><dd className="mono">{setup.token_file}</dd>
                  <dt>Audit file</dt><dd className="mono">{setup.audit_file}</dd>
                </dl>
              ) : (
                <p className="muted">Loading setup…</p>
              )}
            </section>

            <section className="card">
              <header className="card-head">
                <div>
                  <h2>Connection</h2>
                  <span className="muted">This console and the daemon it drives.</span>
                </div>
              </header>
              <dl className="settings-grid">
                <dt>Web address</dt>
                <dd>{status ? `${status.web.bind.join(", ")}:${status.web.port}` : "unknown"}</dd>
                <dt>Daemon mode</dt><dd>{daemon?.dry_run ? "dry run" : "applying"}</dd>
                <dt>GitHub poll interval</dt><dd>{daemon?.github_poll_interval ?? "?"}s</dd>
                <dt>UI refresh</dt><dd>{daemon?.ui_tick_interval ?? "?"}s</dd>
                <dt>Global busy cap</dt><dd>{daemon?.global_max_busy ?? "?"}</dd>
                <dt>Scopes</dt><dd>{daemon?.scopes.length ?? 0}</dd>
              </dl>
              <div className="controls">
                <button className="small ghost" onClick={() => void logout()}>
                  <Icon name="logout" size={14} /> Sign out
                </button>
              </div>
            </section>
          </div>
        ) : null}
      </main>

      {showWizard && setup ? (
        <SetupWizard
          initial={setup}
          firstRun={!setup.configured}
          onDone={(saved) => {
            setShowWizard(false);
            if (saved) {
              void loadSetup();
              void refresh();
            }
          }}
          onClose={() => setShowWizard(false)}
        />
      ) : null}
    </div>
  );
}
