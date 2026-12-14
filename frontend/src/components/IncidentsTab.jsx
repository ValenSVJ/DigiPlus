import React, { useMemo, useState } from "react";
import { formatDuration } from "../utils/time";

export default function IncidentsTab({ incidents, onSelect }) {
  const [filter, setFilter] = useState("all");
  const [sort, setSort] = useState({ key: "severity_score", dir: "desc" });

  const counts = useMemo(() => {
    const planned = incidents.filter((x) => x.planned).length;
    return {
      all: incidents.length,
      unplanned: incidents.length - planned,
      planned,
    };
  }, [incidents]);

  const rows = useMemo(() => {
    const filtered = incidents.filter((inc) => {
      if (filter === "planned") return inc.planned;
      if (filter === "unplanned") return !inc.planned;
      return true;
    });
    const mul = sort.dir === "asc" ? 1 : -1;
    return [...filtered].sort((a, b) => {
      let va = a[sort.key];
      let vb = b[sort.key];
      if (sort.key === "planned") {
        va = a.planned ? 1 : 0;
        vb = b.planned ? 1 : 0;
      } else if (sort.key === "ticket") {
        va = a.ticket || "zzz";
        vb = b.ticket || "zzz";
      }
      if (typeof va === "number" && typeof vb === "number") {
        return (va - vb) * mul;
      }
      return String(va).localeCompare(String(vb)) * mul;
    });
  }, [incidents, filter, sort]);

  function toggleSort(key) {
    setSort((prev) => {
      if (prev.key === key) {
        return { key, dir: prev.dir === "asc" ? "desc" : "asc" };
      }
      return { key, dir: key === "site_id" || key === "ticket" ? "asc" : "desc" };
    });
  }

  function renderSortButton(key, label) {
    const active = sort.key === key;
    const arrow = active ? (sort.dir === "asc" ? " ↑" : " ↓") : "";
    return (
      <button type="button" className="sort-btn" onClick={() => toggleSort(key)}>
        {label}
        {arrow && <span aria-hidden="true">{arrow}</span>}
      </button>
    );
  }

  function getAriaSort(key) {
    if (sort.key !== key) return undefined;
    return sort.dir === "asc" ? "ascending" : "descending";
  }

  return (
    <section
      id="panel-incidents"
      role="tabpanel"
      aria-labelledby="tab-incidents"
      className="panel"
    >
      <div className="panel-header">
        <div>
          <h2>Incidents</h2>
          <p className="panel-subtitle">
            Site-level outages (2+ consecutive down slots; overlapping sector outages merged per R5). Select a row to inspect traffic.
          </p>
        </div>
        <div className="filter-tabs" role="group" aria-label="Filter incidents by type">
          <button
            type="button"
            className={`tab-btn ${filter === "all" ? "active" : ""}`}
            onClick={() => setFilter("all")}
          >
            All ({counts.all})
          </button>
          <button
            type="button"
            className={`tab-btn ${filter === "unplanned" ? "active" : ""}`}
            onClick={() => setFilter("unplanned")}
          >
            Unplanned ({counts.unplanned})
          </button>
          <button
            type="button"
            className={`tab-btn ${filter === "planned" ? "active" : ""}`}
            onClick={() => setFilter("planned")}
          >
            Planned ({counts.planned})
          </button>
        </div>
      </div>

      {rows.length === 0 ? (
        <div className="empty-state">No incidents match this filter.</div>
      ) : (
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th aria-sort={getAriaSort("planned")}>{renderSortButton("planned", "Type")}</th>
                <th aria-sort={getAriaSort("site_id")}>{renderSortButton("site_id", "Site")}</th>
                <th aria-sort={getAriaSort("cell_count")}>{renderSortButton("cell_count", "Cells")}</th>
                <th aria-sort={getAriaSort("start_slot")}>{renderSortButton("start_slot", "Start (UTC / IST)")}</th>
                <th aria-sort={getAriaSort("duration_min")}>{renderSortButton("duration_min", "Duration")}</th>
                <th aria-sort={getAriaSort("ticket")}>{renderSortButton("ticket", "Ticket")}</th>
                <th>Reason</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((inc) => (
                <tr
                  key={inc.id}
                  className="clickable-row"
                  tabIndex={0}
                  onClick={(e) => onSelect(inc.cells[0], inc.cells, inc, e.currentTarget)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      onSelect(inc.cells[0], inc.cells, inc, e.currentTarget);
                    }
                  }}
                >
                  <td>
                    {inc.planned ? (
                      <span className="badge badge-planned">▒ Planned</span>
                    ) : (
                      <span className="badge badge-unplanned">▲ Unplanned</span>
                    )}
                  </td>
                  <td className="mono">
                    <strong>{inc.site_id}</strong>
                    <span className="sub-time">
                      {inc.cluster} · {inc.vendor}
                    </span>
                  </td>
                  <td className="mono">{inc.cells.join(", ")}</td>
                  <td className="mono">
                    {inc.start_utc}
                    <span className="sub-time">{inc.start_ist}</span>
                  </td>
                  <td className="mono">
                    {formatDuration(inc.duration_min)}
                    <span className="sub-time">{inc.duration_slots} slots</span>
                  </td>
                  <td>
                    {inc.ticket ? (
                      <>
                        <span className="mono">{inc.ticket}</span>
                        <span className="sub-time">{inc.activity}</span>
                      </>
                    ) : (
                      <span className="sub-time">—</span>
                    )}
                  </td>
                  <td>{inc.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
