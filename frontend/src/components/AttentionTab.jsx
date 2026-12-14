import React, { useMemo } from "react";
import { formatDuration, humanizeReason, pickTzTime } from "../utils/time";

function AttentionCard({ item, tz, onSelect }) {
  const isSleep = item.kind === "sleeping";
  const isPossible = item.kind === "possible_sleeping";
  const badgeClass = isSleep
    ? "badge-sleeping"
    : isPossible
    ? "badge-planned"
    : "badge-unplanned";
  const badgeText = isSleep
    ? "◆ Sleeping suspect"
    : isPossible
    ? "◇ Possible drop"
    : "▲ Unplanned outage";
  const cardClass = isSleep ? "is-sleeping" : isPossible ? "" : "is-unplanned";
  const startText = pickTzTime(item.start_utc, item.start_ist, tz);
  return (
    <button
      type="button"
      className={`attention-card ${cardClass}`}
      onClick={(e) => onSelect(item.cells[0], item.cells, item, e.currentTarget)}
    >
      <div className="att-top">
        <span className={`badge ${badgeClass}`}>{badgeText}</span>
        <span className="att-site">
          {item.site_id} · {item.vendor} ({item.cluster})
        </span>
      </div>
      <div className="att-meta-row">
        <span>Cells: {item.cells.join(", ")}</span>
        <span>{formatDuration(item.duration_min)}</span>
      </div>
      <div className="att-times">{startText}</div>
      <div className="att-reason">{humanizeReason(item.reason)}</div>
    </button>
  );
}

export default function AttentionTab({
  items,
  possibleItems = [],
  filter,
  onChangeFilter,
  searchQuery,
  tz,
  onSelect,
}) {
  const filtered = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return items.filter((item) => {
      if (filter === "sleeping" && item.kind !== "sleeping") return false;
      if (filter === "unplanned" && item.kind === "sleeping") return false;
      if (filter === "possible") return false;
      if (!q) return true;
      return (
        item.site_id.toLowerCase().includes(q) ||
        item.cluster.toLowerCase().includes(q) ||
        item.vendor.toLowerCase().includes(q) ||
        item.cells.some((c) => c.toLowerCase().includes(q))
      );
    });
  }, [items, filter, searchQuery]);

  const filteredPossible = useMemo(() => {
    if (filter !== "all" && filter !== "possible") return [];
    const q = searchQuery.trim().toLowerCase();
    return possibleItems.filter((item) => {
      if (!q) return true;
      return (
        item.site_id.toLowerCase().includes(q) ||
        item.cluster.toLowerCase().includes(q) ||
        item.vendor.toLowerCase().includes(q) ||
        item.cells.some((c) => c.toLowerCase().includes(q))
      );
    });
  }, [possibleItems, filter, searchQuery]);

  const sleeping = filtered
    .filter((x) => x.kind === "sleeping")
    .sort((a, b) => b.duration_min - a.duration_min);
  const unplanned = filtered
    .filter((x) => x.kind !== "sleeping")
    .sort(
      (a, b) =>
        b.cell_count - a.cell_count ||
        b.duration_min - a.duration_min ||
        a.start_slot - b.start_slot
    );

  return (
    <section
      id="panel-attention"
      role="tabpanel"
      aria-labelledby="tab-attention"
      className="panel"
    >
      <div className="panel-header">
        <div>
          <h2>Needs Attention</h2>
          <p className="panel-subtitle">
            Sleeping suspects first, then unplanned outages ordered by cells affected and duration.
          </p>
        </div>
        <div className="filter-tabs" role="group" aria-label="Filter attention items">
          <button
            type="button"
            className={`tab-btn ${filter === "all" ? "active" : ""}`}
            onClick={() => onChangeFilter("all")}
          >
            All ({items.length})
          </button>
          <button
            type="button"
            className={`tab-btn ${filter === "sleeping" ? "active" : ""}`}
            onClick={() => onChangeFilter("sleeping")}
          >
            Sleeping ({items.filter((x) => x.kind === "sleeping").length})
          </button>
          <button
            type="button"
            className={`tab-btn ${filter === "unplanned" ? "active" : ""}`}
            onClick={() => onChangeFilter("unplanned")}
          >
            Unplanned ({items.filter((x) => x.kind !== "sleeping").length})
          </button>
          {possibleItems.length > 0 && (
            <button
              type="button"
              className={`tab-btn ${filter === "possible" ? "active" : ""}`}
              onClick={() => onChangeFilter("possible")}
            >
              Possible ({possibleItems.length})
            </button>
          )}
        </div>
      </div>

      {filtered.length === 0 && filteredPossible.length === 0 ? (
        <div className="empty-state">No matching items require attention.</div>
      ) : (
        <>
          {sleeping.length > 0 && (
            <>
              <div className="attention-section-label">
                Sleeping Suspects ({sleeping.length})
              </div>
              <div className="attention-grid">
                {sleeping.map((item) => (
                  <AttentionCard key={item.id} item={item} tz={tz} onSelect={onSelect} />
                ))}
              </div>
            </>
          )}

          {unplanned.length > 0 && (
            <>
              <div className="attention-section-label">
                Unplanned Outages ({unplanned.length})
              </div>
              <div className="attention-grid">
                {unplanned.map((item) => (
                  <AttentionCard key={item.id} item={item} tz={tz} onSelect={onSelect} />
                ))}
              </div>
            </>
          )}

          {filteredPossible.length > 0 && (
            <>
              <div className="attention-section-label">
                Possible Sleeping Drops (Non-Zero) ({filteredPossible.length})
              </div>
              <div className="attention-grid">
                {filteredPossible.map((item) => (
                  <AttentionCard key={item.id} item={item} tz={tz} onSelect={onSelect} />
                ))}
              </div>
            </>
          )}
        </>
      )}
    </section>
  );
}
