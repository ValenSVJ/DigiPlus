import React from "react";
import { formatDuration } from "../utils/time";

function AttentionCard({ item, onSelect }) {
  const isSleep = item.kind === "sleeping";
  return (
    <button
      type="button"
      className={`attention-card ${isSleep ? "is-sleeping" : "is-unplanned"}`}
      onClick={(e) => onSelect(item.cells[0], item.cells, item, e.currentTarget)}
    >
      <div className="att-top">
        <span className={`badge ${isSleep ? "badge-sleeping" : "badge-unplanned"}`}>
          {isSleep ? "◆ Sleeping suspect" : "▲ Unplanned outage"}
        </span>
        <span className="att-site">
          {item.site_id} · {item.vendor} ({item.cluster})
        </span>
      </div>
      <div className="att-meta-row">
        <span>Cells: {item.cells.join(", ")}</span>
        <span>
          {formatDuration(item.duration_min)} ({item.duration_slots} slots)
        </span>
      </div>
      <div className="att-times">
        {item.start_utc} / {item.start_ist}
      </div>
      <div className="att-reason">{item.reason}</div>
    </button>
  );
}

export default function AttentionTab({ items, onSelect }) {
  const sleeping = items
    .filter((x) => x.kind === "sleeping")
    .sort((a, b) => b.severity_score - a.severity_score);
  const unplanned = items
    .filter((x) => x.kind !== "sleeping")
    .sort((a, b) => b.severity_score - a.severity_score);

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
            Sleeping suspects first, followed by unplanned outages ordered by severity. Select any card to inspect Day 1 vs Day 2 traffic.
          </p>
        </div>
        <span className="count-pill">{items.length} items</span>
      </div>

      {items.length === 0 ? (
        <div className="empty-state">
          No sleeping suspects or unplanned outages detected.
        </div>
      ) : (
        <>
          {sleeping.length > 0 && (
            <>
              <div className="attention-section-label">
                Sleeping Suspects ({sleeping.length})
              </div>
              <div className="attention-grid">
                {sleeping.map((item) => (
                  <AttentionCard key={item.id} item={item} onSelect={onSelect} />
                ))}
              </div>
            </>
          )}

          {unplanned.length > 0 && (
            <>
              <div className="attention-section-label">
                Unplanned Outages by Severity ({unplanned.length})
              </div>
              <div className="attention-grid">
                {unplanned.map((item) => (
                  <AttentionCard key={item.id} item={item} onSelect={onSelect} />
                ))}
              </div>
            </>
          )}
        </>
      )}
    </section>
  );
}
