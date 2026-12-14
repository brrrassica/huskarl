import { useCallback, useEffect, useState } from "react";
import { api, type AuditEntry } from "./api";
import { Icon } from "./icons";

function fmtTs(epoch: number): string {
  return new Date(epoch * 1000).toLocaleString();
}

export default function AuditView() {
  const [entries, setEntries] = useState<AuditEntry[]>([]);
  const [limit, setLimit] = useState(200);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    try {
      const result = await api.audit(limit);
      setEntries([...result.entries].reverse());
      setError("");
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    }
  }, [limit]);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <section className="card">
      <header className="card-head">
        <div>
          <h2>Audit log</h2>
          <span className="muted">Newest first · control, key and access records.</span>
        </div>
        <div className="controls audit-tools">
          <select
            value={String(limit)}
            onChange={(event) => setLimit(Number(event.target.value))}
            aria-label="Audit entries to load"
          >
            {[100, 200, 500].map((value) => (
              <option key={value} value={value}>{value} entries</option>
            ))}
          </select>
          <button className="small ghost" onClick={() => void load()}>
            <Icon name="refresh" size={14} /> Refresh
          </button>
        </div>
      </header>

      {error ? <p className="error-line">{error}</p> : null}
      {entries.length === 0 && !error ? <p className="muted">No audit entries yet.</p> : null}
      {entries.length > 0 ? (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>time</th>
                <th>action</th>
                <th>result</th>
                <th>target</th>
                <th>caller</th>
                <th>client</th>
                <th>request</th>
              </tr>
            </thead>
            <tbody>
              {entries.map((entry, index) => (
                <tr key={`${entry.ts}-${index}`}>
                  <td className="mono">{fmtTs(entry.ts)}</td>
                  <td>{entry.action}</td>
                  <td>
                    <span className={entry.result === "ok" || entry.result === "authorized"
                      ? "badge badge-active" : "badge badge-warn"}>
                      {entry.result || "ok"}
                    </span>
                  </td>
                  <td className="mono">{entry.target || "—"}</td>
                  <td>{entry.key_name || entry.gh_account || "operator"}</td>
                  <td className="mono">{entry.client_ip || "—"}</td>
                  <td className="mono">{entry.request_id || "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </section>
  );
}
