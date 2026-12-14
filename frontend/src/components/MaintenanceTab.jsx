import React from "react";

export default function MaintenanceTab({ windows }) {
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
            All {windows.length} approved windows from maintenance.csv. Windows with no observed outage indicate work caused no downtime or did not occur.
          </p>
        </div>
        <span className="count-pill">{windows.length} windows</span>
      </div>

      {windows.length === 0 ? (
        <div className="empty-state">No maintenance windows found.</div>
      ) : (
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>Ticket</th>
                <th>Site</th>
                <th>Activity</th>
                <th>Window (UTC)</th>
                <th>Window (IST)</th>
                <th>Observed Status</th>
              </tr>
            </thead>
            <tbody>
              {windows.map((w) => (
                <tr key={w.ticket}>
                  <td className="mono">
                    <strong>{w.ticket}</strong>
                  </td>
                  <td className="mono">{w.site_id}</td>
                  <td>{w.activity}</td>
                  <td className="mono">
                    {w.start_utc} → {w.end_utc}
                  </td>
                  <td className="mono">
                    {w.start_ist} → {w.end_ist}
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
