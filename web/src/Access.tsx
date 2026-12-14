import { useCallback, useEffect, useState } from "react";
import type { FormEvent } from "react";
import {
  api,
  type ApiKey,
  type ClientSession,
  type ClientsResponse,
  type SetupResponse,
} from "./api";
import { Icon } from "./icons";

const SCOPES = ["read", "control", "admin"] as const;

type Notice = { text: string; error?: boolean };

function errText(exc: unknown): string {
  return exc instanceof Error ? exc.message : String(exc);
}

function NoticeLine({ notice }: { notice: Notice | null }) {
  if (!notice) return null;
  return <p className={notice.error ? "error-line" : "muted"}>{notice.text}</p>;
}

function fmtWhen(epoch?: number | null): string {
  if (!epoch) return "never";
  return new Date(epoch * 1000).toLocaleString();
}

function fmtIn(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

function keyState(key: ApiKey): { label: string; className: string } {
  if (key.revoked_at) return { label: "revoked", className: "badge badge-warn" };
  if (key.expires_at && key.expires_at <= Date.now() / 1000) {
    return { label: "expired", className: "badge badge-warn" };
  }
  return { label: "active", className: "badge badge-active" };
}

function ApiKeys() {
  const [keys, setKeys] = useState<ApiKey[]>([]);
  const [name, setName] = useState("");
  const [scopes, setScopes] = useState<string[]>(["read"]);
  const [expiresDays, setExpiresDays] = useState("");
  const [rateLimit, setRateLimit] = useState("");
  const [secret, setSecret] = useState<{ name: string; value: string } | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busy, setBusy] = useState(false);

  const notify = (text: string, error = false) => setNotice({ text, error });

  const load = useCallback(async () => {
    try {
      const result = await api.keys();
      setKeys(result.keys);
    } catch (exc) {
      setNotice({ text: errText(exc), error: true });
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  function toggleScope(scope: string) {
    setScopes((current) =>
      current.includes(scope)
        ? current.filter((entry) => entry !== scope)
        : [...current, scope],
    );
  }

  async function create(event: FormEvent) {
    event.preventDefault();
    if (!name.trim() || scopes.length === 0) return;
    const payload: {
      name: string;
      scopes: string[];
      expires_days?: number;
      rate_limit?: number;
    } = { name: name.trim(), scopes };
    const days = Number(expiresDays);
    if (expiresDays.trim()) {
      if (!Number.isFinite(days) || days <= 0) {
        notify("Expiry must be a positive number of days.", true);
        return;
      }
      payload.expires_days = days;
    }
    const rate = Number(rateLimit);
    if (rateLimit.trim()) {
      if (!Number.isInteger(rate) || rate <= 0) {
        notify("Requests per minute must be a positive whole number.", true);
        return;
      }
      payload.rate_limit = rate;
    }
    setBusy(true);
    setNotice(null);
    try {
      const result = await api.createKey(payload);
      setSecret({ name: result.key.name, value: result.secret });
      setName("");
      setScopes(["read"]);
      setExpiresDays("");
      setRateLimit("");
      await load();
    } catch (exc) {
      notify(errText(exc), true);
    } finally {
      setBusy(false);
    }
  }

  async function revoke(key: ApiKey) {
    if (!window.confirm(`Revoke API key "${key.name}"? Clients using it stop working immediately.`)) {
      return;
    }
    setBusy(true);
    try {
      await api.revokeKey(key.id);
      await load();
      notify(`Revoked ${key.name}.`);
    } catch (exc) {
      notify(errText(exc), true);
    } finally {
      setBusy(false);
    }
  }

  async function rotate(key: ApiKey) {
    if (!window.confirm(`Replace the secret for "${key.name}"? The old secret stops working.`)) {
      return;
    }
    setBusy(true);
    try {
      const result = await api.rotateKey(key.id);
      setSecret({ name: result.key.name, value: result.secret });
      setNotice(null);
      await load();
    } catch (exc) {
      notify(errText(exc), true);
    } finally {
      setBusy(false);
    }
  }

  async function copySecret(value: string) {
    if (!navigator.clipboard) {
      notify("Copy is unavailable; select the secret manually.", true);
      return;
    }
    try {
      await navigator.clipboard.writeText(value);
      notify("Secret copied.");
    } catch {
      notify("Copy failed; select the secret manually.", true);
    }
  }

  return (
    <section className="card">
      <header className="card-head">
        <div>
          <h2>API keys</h2>
          <span className="muted">Scoped bearer credentials for automation and LLM clients.</span>
        </div>
        <span className="badge"><Icon name="shield" size={13} /> hashed at rest</span>
      </header>

      {secret ? (
        <div className="secret-box">
          <p>
            <strong>Secret for {secret.name}</strong> is shown once. Copy it now.
          </p>
          <code className="secret-value">{secret.value}</code>
          <div className="controls">
            <button className="small" onClick={() => void copySecret(secret.value)}>
              Copy
            </button>
            <button className="small ghost" onClick={() => setSecret(null)}>
              Done
            </button>
          </div>
        </div>
      ) : null}

      <form className="inline-form key-form" onSubmit={create}>
        <input
          value={name}
          onChange={(event) => setName(event.target.value)}
          placeholder="key name"
          maxLength={64}
          required
          aria-label="API key name"
        />
        <div className="scope-picks">
          {SCOPES.map((scope) => (
            <label key={scope}>
              <input
                type="checkbox"
                checked={scopes.includes(scope)}
                onChange={() => toggleScope(scope)}
              />
              {scope}
            </label>
          ))}
        </div>
        <input
          value={expiresDays}
          onChange={(event) => setExpiresDays(event.target.value)}
          placeholder="expires (days)"
          inputMode="numeric"
          aria-label="Days until expiry"
        />
        <input
          value={rateLimit}
          onChange={(event) => setRateLimit(event.target.value)}
          placeholder="requests/min"
          inputMode="numeric"
          aria-label="Requests per minute"
        />
        <button type="submit" disabled={busy || !name.trim() || scopes.length === 0}>
          <Icon name="plus" size={15} /> Create
        </button>
      </form>

      <NoticeLine notice={notice} />

      {keys.length === 0 ? (
        <p className="muted">No API keys yet.</p>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>name</th>
                <th>scopes</th>
                <th>status</th>
                <th>created</th>
                <th>last used</th>
                <th>expires</th>
                <th>req/min</th>
                <th>actions</th>
              </tr>
            </thead>
            <tbody>
              {keys.map((key) => {
                const state = keyState(key);
                return (
                  <tr key={key.id}>
                    <td>
                      {key.name}
                      <div className="muted mono">{key.id}</div>
                    </td>
                    <td>{key.scopes.join(", ")}</td>
                    <td><span className={state.className}>{state.label}</span></td>
                    <td>{fmtWhen(key.created_at)}</td>
                    <td>{fmtWhen(key.last_used_at)}</td>
                    <td>{key.expires_at ? fmtWhen(key.expires_at) : "never"}</td>
                    <td>{key.rate_limit ?? "default"}</td>
                    <td className="row-actions">
                      <button
                        className="small"
                        disabled={busy || state.label !== "active"}
                        onClick={() => void rotate(key)}
                      >
                        Rotate
                      </button>
                      <button
                        className="small danger"
                        disabled={busy || Boolean(key.revoked_at)}
                        onClick={() => void revoke(key)}
                      >
                        Revoke
                      </button>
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

function Clients() {
  const [data, setData] = useState<ClientsResponse | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busy, setBusy] = useState("");

  const load = useCallback(async () => {
    try {
      setData(await api.clients());
      setNotice(null);
    } catch (exc) {
      setNotice({ text: errText(exc), error: true });
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function revoke(session: ClientSession) {
    const where = session.client_ip || "unknown client";
    if (!window.confirm(`Revoke the session from ${where}? That browser is signed out.`)) {
      return;
    }
    setBusy(session.id);
    try {
      await api.revokeClient(session.id);
      await load();
      setNotice({ text: "Session revoked." });
    } catch (exc) {
      setNotice({ text: errText(exc), error: true });
    } finally {
      setBusy("");
    }
  }

  return (
    <section className="card">
      <header className="card-head">
        <div>
          <h2>Connected clients</h2>
          <span className="muted">
            Browser sessions signed in with the operator token.
          </span>
        </div>
        <button className="small ghost" onClick={() => void load()}>
          <Icon name="refresh" size={14} /> Refresh
        </button>
      </header>

      {data ? (
        <p className="muted">
          {data.sessions.length} session{data.sessions.length === 1 ? "" : "s"} ·{" "}
          {data.active_api_keys} active API key{data.active_api_keys === 1 ? "" : "s"}
        </p>
      ) : null}
      <NoticeLine notice={notice} />

      {data && data.sessions.length === 0 ? (
        <p className="muted">No connected clients.</p>
      ) : null}
      {data && data.sessions.length > 0 ? (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>client</th>
                <th>agent</th>
                <th>last seen</th>
                <th>expires</th>
                <th>actions</th>
              </tr>
            </thead>
            <tbody>
              {data.sessions.map((session) => (
                <tr key={session.id}>
                  <td>
                    {session.client_ip || "unknown"}
                    {session.current ? <span className="badge badge-active"> this</span> : null}
                  </td>
                  <td className="mono client-agent" title={session.user_agent}>
                    {session.user_agent || "unknown"}
                  </td>
                  <td>{fmtWhen(session.last_seen_at)}</td>
                  <td>{fmtIn(session.expires_in)}</td>
                  <td className="row-actions">
                    <button
                      className="small danger"
                      disabled={Boolean(session.current) || busy === session.id}
                      onClick={() => void revoke(session)}
                    >
                      Revoke
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </section>
  );
}

function Network({
  setup,
  onSaved,
}: {
  setup: SetupResponse | null;
  onSaved: () => void;
}) {
  const [bind, setBind] = useState("");
  const [port, setPort] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);

  useEffect(() => {
    if (!setup) return;
    setBind(setup.bind.join(", "));
    setPort(String(setup.port));
  }, [setup]);

  async function save(event: FormEvent) {
    event.preventDefault();
    const addresses = bind
      .split(",")
      .map((entry) => entry.trim())
      .filter(Boolean);
    const portNumber = Number(port);
    if (
      addresses.length === 0 ||
      !Number.isInteger(portNumber) ||
      portNumber < 1 ||
      portNumber > 65535
    ) {
      setNotice({
        text: "Enter at least one address and a port from 1 to 65535.",
        error: true,
      });
      return;
    }
    setBusy(true);
    setNotice(null);
    try {
      const result = await api.saveSetup({ bind: addresses, port: portNumber });
      setNotice({
        text: result.restart_required
          ? "Saved. Restart huskarl to listen on the new address/port."
          : "Saved.",
      });
      onSaved();
    } catch (exc) {
      setNotice({ text: errText(exc), error: true });
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="card">
      <header className="card-head">
        <div>
          <h2>Listening address</h2>
          <span className="muted">
            Where this console accepts connections. Bind/port changes need a restart.
          </span>
        </div>
        {setup ? (
          <span className="badge mono">{setup.bind.join(", ")}:{setup.port}</span>
        ) : null}
      </header>
      <form className="inline-form" onSubmit={save}>
        <input
          value={bind}
          onChange={(event) => setBind(event.target.value)}
          placeholder="127.0.0.1, lan, tailscale"
          aria-label="Listen addresses"
        />
        <input
          value={port}
          onChange={(event) => setPort(event.target.value)}
          placeholder="port"
          inputMode="numeric"
          aria-label="Listen port"
          className="port-input"
        />
        <button type="submit" disabled={busy}>
          {busy ? "Saving…" : "Save"}
        </button>
      </form>
      <NoticeLine notice={notice} />
    </section>
  );
}

export default function Access({
  setup,
  onSaved,
}: {
  setup: SetupResponse | null;
  onSaved: () => void;
}) {
  return (
    <div className="view">
      <ApiKeys />
      <Network setup={setup} onSaved={onSaved} />
      <Clients />
    </div>
  );
}
