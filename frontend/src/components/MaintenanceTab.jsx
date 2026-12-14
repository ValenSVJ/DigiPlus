import React, { useMemo } from "react";
import { pickTzTime } from "../utils/time";

export default function MaintenanceTab({ windows, searchQuery, tz }) {
  const filtered = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return windows;
    return windows.filter(
      (w) =>
        w.site_id.toLowerCase().includes(q) ||
        w.ticket.toLowerCase().includes(q) ||
        w.activity.toLowerCase().includes(q)
    );
  }, [windows, searchQuery]);

  return (
    <section
      id="panel-maintenance"
      role="tabpanel"
      aria-labelledby="tab-maintenance"
      className="panel"
    >
      <div className="panel-header">
        <div>
          <h2>Approved Maintenance Windows</h2>
          <p className="panel-subtitle">
            Approved change windows. Windows with no observed outage indicate work caused no downtime or did not occur.
          </p>
        </div>
        <span className="count-pill">{filtered.length} windows</span>
      </div>

      {filtered.length === 0 ? (
        <div className="empty-state">No maintenance windows match this search.</div>
      ) : (
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>Ticket</th>
                <th>Site</th>
                <th>Activity</th>
                <th>Window ({tz})</th>
                <th>Observed Status</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((w) => (
                <tr key={w.ticket}>
                  <td className="mono">
                    <strong>{w.ticket}</strong>
                  </td>
                  <td className="mono">{w.site_id}</td>
                  <td>{w.activity}</td>
                  <td className="mono">
                    {pickTzTime(w.start_utc, w.start_ist, tz)} →{" "}
                    {pickTzTime(w.end_utc, w.end_ist, tz)}
                  </td>
                  <td>
                    {w.matched_incident ? (
                      <span className="badge badge-planned">▒ Outage matched</span>
                    ) : (
                      <span className="badge badge-neutral">○ No outage observed</span>
                    )}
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
