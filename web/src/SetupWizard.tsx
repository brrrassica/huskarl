import { useEffect, useMemo, useState } from "react";
import {
  api,
  type GhAccount,
  type SetupPayload,
  type SetupResponse,
  type SetupSaveResponse,
} from "./api";
import { Icon } from "./icons";

type Props = {
  initial: SetupResponse;
  firstRun: boolean;
  onDone: (saved: boolean) => void;
  onClose?: () => void;
};

const STEPS = [
  { key: "welcome", title: "Welcome", icon: "spark" as const },
  { key: "github", title: "GitHub identity", icon: "github" as const },
  { key: "runner", title: "Runner defaults", icon: "server" as const },
  { key: "network", title: "Network", icon: "network" as const },
  { key: "review", title: "Review", icon: "check" as const },
];

const BIND_PRESETS = [
  { value: "127.0.0.1", label: "Localhost", hint: "127.0.0.1" },
  { value: "lan", label: "LAN", hint: "auto-detected IPv4" },
  { value: "tailscale", label: "Tailscale", hint: "auto-detected IP" },
];

export default function SetupWizard({ initial, firstRun, onDone, onClose }: Props) {
  const [step, setStep] = useState(0);
  const [ghHost, setGhHost] = useState(initial.gh_host || "github.com");
  const [ghAccount, setGhAccount] = useState(initial.gh_account);
  const [ghConfigDir, setGhConfigDir] = useState(initial.gh_config_dir);
  const [runnerRoot, setRunnerRoot] = useState(initial.runner_root);
  const [runnerUser, setRunnerUser] = useState(initial.runner_user);
  const [runnerVersion, setRunnerVersion] = useState(initial.runner_version);
  const [bind, setBind] = useState<string[]>(initial.bind.length ? initial.bind : ["127.0.0.1"]);
  const [port, setPort] = useState(String(initial.port || 6767));
  const [customBind, setCustomBind] = useState("");
  const [accounts, setAccounts] = useState<GhAccount[]>([]);
  const [accountsError, setAccountsError] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<SetupSaveResponse | null>(null);

  useEffect(() => {
    api
      .ghAccounts()
      .then((data) => {
        setAccounts(data.accounts);
        setAccountsError("");
      })
      .catch((exc) => setAccountsError(exc instanceof Error ? exc.message : String(exc)));
  }, []);

  const customBinds = useMemo(
    () => bind.filter((entry) => !BIND_PRESETS.some((preset) => preset.value === entry)),
    [bind],
  );

  function toggleBind(entry: string) {
    setBind((current) =>
      current.includes(entry) ? current.filter((item) => item !== entry) : [...current, entry],
    );
  }

  function addCustomBind() {
    const value = customBind.trim();
    if (!value) return;
    setBind((current) => (current.includes(value) ? current : [...current, value]));
    setCustomBind("");
  }

  const portNumber = Number(port);
  const stepError = (() => {
    if (step === 1 && !ghHost.trim()) return "GitHub host is required (usually github.com).";
    if (step === 1 && !ghAccount.trim()) return "Pick a GitHub account so huskarl can manage runners.";
    if (step === 2 && !runnerRoot.trim()) return "Runner directory is required.";
    if (step === 2 && !runnerUser.trim()) return "Runner user is required.";
    if (step === 3 && bind.length === 0) return "Choose at least one address to listen on.";
    if (step === 3 && (!Number.isInteger(portNumber) || portNumber < 1 || portNumber > 65535))
      return "Port must be between 1 and 65535.";
    return "";
  })();

  async function finish() {
    const payload: SetupPayload = {
      gh_host: ghHost.trim(),
      gh_account: ghAccount.trim(),
      gh_config_dir: ghConfigDir.trim(),
      runner_root: runnerRoot.trim(),
      runner_user: runnerUser.trim(),
      runner_version: runnerVersion.trim(),
      bind,
      port: portNumber,
    };
    setSaving(true);
    setError("");
    try {
      setResult(await api.saveSetup(payload));
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setSaving(false);
    }
  }

  const active = STEPS[step];

  if (result) {
    return (
      <div className="wizard-backdrop">
        <div className="wizard wizard-done">
          <div className="done-mark">
            <Icon name="check" size={30} />
          </div>
          <h1>You're all set</h1>
          <p className="muted">
            huskarl saved your settings{result.restart_required ? " · restart the daemon to apply the new bind/port" : ""}.
          </p>
          <div className="wizard-done-list">
            <div><Icon name="runners" /> Next: add a scope and create your first runner.</div>
            <div><Icon name="shield" /> Admin actions use your <code>gh</code> login.</div>
            <div><Icon name="config" /> Fine-tune anything later in Configuration.</div>
          </div>
          <button onClick={() => onDone(true)}>Go to dashboard</button>
        </div>
      </div>
    );
  }

  return (
    <div className="wizard-backdrop">
      <div className="wizard">
        <aside className="wizard-rail">
          <div className="wizard-brand">
            <span className="brand-mark">h</span>
            <div>
              <strong>huskarl</strong>
              <span className="muted">setup</span>
            </div>
          </div>
          <ol className="wizard-steps">
            {STEPS.map((entry, index) => (
              <li
                key={entry.key}
                className={index === step ? "active" : index < step ? "complete" : ""}
              >
                <span className="step-dot">
                  {index < step ? <Icon name="check" size={13} /> : <Icon name={entry.icon} size={15} />}
                </span>
                <span>{entry.title}</span>
              </li>
            ))}
          </ol>
          <div className="wizard-rail-foot">
            {firstRun ? (
              <button className="link" onClick={() => onDone(false)}>
                Skip for now
              </button>
            ) : (
              <button className="link" onClick={onClose}>
                Cancel
              </button>
            )}
          </div>
        </aside>

        <section className="wizard-main">
          <header className="wizard-head">
            <span className="eyebrow">
              Step {step + 1} of {STEPS.length}
            </span>
            <h2>{active.title}</h2>
          </header>

          <div className="wizard-body">
            {step === 0 ? (
              <div className="wizard-welcome">
                <h1>Run GitHub Actions runners without the babysitting.</h1>
                <p className="muted">
                  huskarl scales self-hosted runners for your repos and orgs, and this console is
                  where you steer it. Let's get the essentials configured first.
                </p>
                <div className="wizard-highlights">
                  <div className="highlight">
                    <Icon name="runners" />
                    <div>
                      <strong>Provision runners</strong>
                      <span className="muted">Create, activate and discard from one place.</span>
                    </div>
                  </div>
                  <div className="highlight">
                    <Icon name="dashboard" />
                    <div>
                      <strong>Watch the governor</strong>
                      <span className="muted">Queue depth, budget, memory and quiet timers.</span>
                    </div>
                  </div>
                  <div className="highlight">
                    <Icon name="shield" />
                    <div>
                      <strong>Stay in control</strong>
                      <span className="muted">Every mutation is confirmed and audited.</span>
                    </div>
                  </div>
                </div>
              </div>
            ) : null}

            {step === 1 ? (
              <div className="wizard-form">
                <p className="muted">
                  huskarl delegates GitHub admin actions to the <code>gh</code> CLI. Pick the
                  account the daemon should use; no token is stored by huskarl.
                </p>
                <label className="field">
                  <span>GitHub host</span>
                  <input value={ghHost} onChange={(event) => setGhHost(event.target.value)} />
                </label>
                <label className="field">
                  <span>Account</span>
                  <select value={ghAccount} onChange={(event) => setGhAccount(event.target.value)}>
                    <option value="">Select an account…</option>
                    {accounts.map((entry) => (
                      <option key={`${entry.host}/${entry.account}`} value={entry.account}>
                        {entry.account} · {entry.host}
                        {entry.active ? " (active)" : ""}
                      </option>
                    ))}
                    {ghAccount && !accounts.some((entry) => entry.account === ghAccount) ? (
                      <option value={ghAccount}>{ghAccount}</option>
                    ) : null}
                  </select>
                </label>
                {accountsError ? (
                  <p className="hint warn">
                    <Icon name="alert" size={15} /> Could not list gh accounts: {accountsError}.
                    You can type an account name in Configuration later.
                  </p>
                ) : null}
                <label className="field">
                  <span>gh config directory <span className="muted">(optional)</span></span>
                  <input
                    value={ghConfigDir}
                    onChange={(event) => setGhConfigDir(event.target.value)}
                    placeholder="default: the daemon user's gh config"
                  />
                </label>
                <p className="hint">
                  <Icon name="shield" size={15} /> The daemon usually runs as root, so the login must
                  exist for root's gh config or the directory above must point at a readable one.
                </p>
              </div>
            ) : null}

            {step === 2 ? (
              <div className="wizard-form">
                <p className="muted">
                  Where runner installs live and which user owns them. These are used when you
                  create or discard a runner.
                </p>
                <label className="field">
                  <span>Runner directory</span>
                  <input value={runnerRoot} onChange={(event) => setRunnerRoot(event.target.value)} />
                </label>
                <label className="field">
                  <span>Runner user</span>
                  <input value={runnerUser} onChange={(event) => setRunnerUser(event.target.value)} />
                </label>
                <label className="field">
                  <span>Pinned runner version <span className="muted">(optional)</span></span>
                  <input
                    value={runnerVersion}
                    onChange={(event) => setRunnerVersion(event.target.value)}
                    placeholder="e.g. 2.319.1"
                  />
                </label>
                <p className="hint">
                  <Icon name="server" size={15} /> A pinned version makes provisioning
                  reproducible; leave it empty to use the latest.
                </p>
              </div>
            ) : null}

            {step === 3 ? (
              <div className="wizard-form">
                <p className="muted">
                  Where the console listens. Keep localhost for a single machine, add{" "}
                  <code>tailscale</code> or a LAN address to reach it from other devices.
                </p>
                <div className="chip-row">
                  {BIND_PRESETS.map((preset) => (
                    <button
                      key={preset.value}
                      className={`chip ${bind.includes(preset.value) ? "chip-on" : ""}`}
                      onClick={() => toggleBind(preset.value)}
                      type="button"
                    >
                      {bind.includes(preset.value) ? <Icon name="check" size={14} /> : null}
                      {preset.label}
                      <span className="muted">{preset.hint}</span>
                    </button>
                  ))}
                  {customBinds.map((entry) => (
                    <button
                      key={entry}
                      className="chip chip-on"
                      onClick={() => toggleBind(entry)}
                      type="button"
                    >
                      <Icon name="check" size={14} />
                      {entry}
                    </button>
                  ))}
                </div>
                <div className="inline-form">
                  <input
                    value={customBind}
                    onChange={(event) => setCustomBind(event.target.value)}
                    placeholder="LAN address, e.g. 192.168.1.10"
                    onKeyDown={(event) => {
                      if (event.key === "Enter") {
                        event.preventDefault();
                        addCustomBind();
                      }
                    }}
                  />
                  <button className="ghost small" onClick={addCustomBind} type="button">
                    <Icon name="plus" size={14} /> Add
                  </button>
                </div>
                <label className="field field-narrow">
                  <span>Port</span>
                  <input
                    value={port}
                    onChange={(event) => setPort(event.target.value)}
                    inputMode="numeric"
                  />
                </label>
                <p className="hint">
                  <Icon name="alert" size={15} /> Bind and port changes need a daemon restart;
                  everything else reloads immediately.
                </p>
              </div>
            ) : null}

            {step === 4 ? (
              <div className="wizard-review">
                <div className="review-group">
                  <h3><Icon name="github" size={16} /> GitHub</h3>
                  <dl>
                    <dt>Host</dt><dd>{ghHost || "github.com"}</dd>
                    <dt>Account</dt><dd>{ghAccount || "not set"}</dd>
                    <dt>gh config</dt><dd>{ghConfigDir || "daemon default"}</dd>
                  </dl>
                </div>
                <div className="review-group">
                  <h3><Icon name="server" size={16} /> Runners</h3>
                  <dl>
                    <dt>Directory</dt><dd>{runnerRoot}</dd>
                    <dt>User</dt><dd>{runnerUser}</dd>
                    <dt>Version</dt><dd>{runnerVersion || "latest"}</dd>
                  </dl>
                </div>
                <div className="review-group">
                  <h3><Icon name="network" size={16} /> Network</h3>
                  <dl>
                    <dt>Bind</dt><dd>{bind.join(", ") || "none"}</dd>
                    <dt>Port</dt><dd>{port}</dd>
                  </dl>
                </div>
              </div>
            ) : null}

            {stepError && step > 0 ? <p className="error-line">{stepError}</p> : null}
            {error ? <p className="error-line">{error}</p> : null}
          </div>

          <footer className="wizard-foot">
            <button
              className="ghost"
              onClick={() => setStep((value) => Math.max(0, value - 1))}
              disabled={step === 0 || saving}
            >
              <Icon name="arrow-left" size={15} /> Back
            </button>
            {step < STEPS.length - 1 ? (
              <button
                onClick={() => setStep((value) => value + 1)}
                disabled={Boolean(stepError)}
              >
                Continue <Icon name="arrow-right" size={15} />
              </button>
            ) : (
              <button onClick={() => void finish()} disabled={saving}>
                {saving ? "Saving…" : "Finish setup"} <Icon name="check" size={15} />
              </button>
            )}
          </footer>
        </section>
      </div>
    </div>
  );
}
