import React, { useMemo, useState } from "react";
import { formatDuration, pickTzTime } from "../utils/time";

export default function IncidentsTab({
  incidents,
  siteCellTotals,
  filter,
  onChangeFilter,
  searchQuery,
  tz,
  onSelect,
}) {
  // Default sort: cells affected descending, then duration descending
  const [sort, setSort] = useState({ key: "cell_count", dir: "desc" });

  const searchFiltered = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return incidents;
    return incidents.filter(
      (inc) =>
        inc.site_id.toLowerCase().includes(q) ||
        inc.cluster.toLowerCase().includes(q) ||
        inc.vendor.toLowerCase().includes(q) ||
        (inc.ticket && inc.ticket.toLowerCase().includes(q)) ||
        inc.cells.some((c) => c.toLowerCase().includes(q))
    );
  }, [incidents, searchQuery]);

  const counts = useMemo(() => {
    const planned = searchFiltered.filter((x) => x.planned).length;
    return {
      all: searchFiltered.length,
      unplanned: searchFiltered.length - planned,
      planned,
    };
  }, [searchFiltered]);

  const maxDurationMin = useMemo(() => {
    return incidents.reduce((m, x) => Math.max(m, x.duration_min), 1);
  }, [incidents]);

  const rows = useMemo(() => {
    const filtered = searchFiltered.filter((inc) => {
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
        if (va !== vb) return (va - vb) * mul;
      } else {
        const cmp = String(va).localeCompare(String(vb)) * mul;
        if (cmp !== 0) return cmp;
      }
      // Secondary tie-breakers: cells affected desc, then duration desc, then start
      return (
        b.cell_count - a.cell_count ||
        b.duration_min - a.duration_min ||
        a.start_slot - b.start_slot
      );
    });
  }, [searchFiltered, filter, sort]);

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
            Site outages lasting 10+ minutes; overlapping sector outages are combined. Select a row to inspect traffic.
          </p>
        </div>
        <div className="filter-tabs" role="group" aria-label="Filter incidents by type">
          <button
            type="button"
            className={`tab-btn ${filter === "all" ? "active" : ""}`}
            onClick={() => onChangeFilter("all")}
          >
            All ({counts.all})
          </button>
          <button
            type="button"
            className={`tab-btn ${filter === "unplanned" ? "active" : ""}`}
            onClick={() => onChangeFilter("unplanned")}
          >
            Unplanned ({counts.unplanned})
          </button>
          <button
            type="button"
            className={`tab-btn ${filter === "planned" ? "active" : ""}`}
            onClick={() => onChangeFilter("planned")}
          >
            Planned ({counts.planned})
          </button>
        </div>
      </div>

      {rows.length === 0 ? (
        <div className="empty-state">No incidents match the current filter.</div>
      ) : (
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th aria-sort={getAriaSort("planned")}>{renderSortButton("planned", "Type")}</th>
                <th aria-sort={getAriaSort("site_id")}>{renderSortButton("site_id", "Site")}</th>
                <th aria-sort={getAriaSort("cell_count")}>{renderSortButton("cell_count", "Cells affected")}</th>
                <th aria-sort={getAriaSort("start_slot")}>{renderSortButton("start_slot", `Start (${tz})`)}</th>
                <th aria-sort={getAriaSort("duration_min")}>{renderSortButton("duration_min", "Duration")}</th>
                <th aria-sort={getAriaSort("ticket")}>{renderSortButton("ticket", "Ticket")}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((inc) => {
                const siteTotal = siteCellTotals[inc.site_id] || 3;
                const barPct = Math.max(8, Math.round((inc.duration_min / maxDurationMin) * 100));
                return (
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
                    <td className="mono">
                      <strong>
                        {inc.cell_count} of {siteTotal}
                      </strong>
                      <span className="sub-time">{inc.cells.join(", ")}</span>
                    </td>
                    <td className="mono">
                      {pickTzTime(inc.start_utc, inc.start_ist, tz)}
                    </td>
                    <td className="mono">
                      <div className="dur-cell">
                        <span>{formatDuration(inc.duration_min)}</span>
                        <span className="dur-bar-bg" aria-hidden="true">
                          <span
                            className={`dur-bar-fill ${inc.planned ? "dur-bar-planned" : "dur-bar-unplanned"}`}
                            style={{ width: `${barPct}%`, display: "block" }}
                          />
                        </span>
                      </div>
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
