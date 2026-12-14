import React, { useMemo } from "react";
import { formatDuration, pickTzTime } from "../utils/time";

export default function OverviewStrip({
  overview,
  incidents,
  tz,
  activeTab,
  onSelectItem,
  onCardAction,
}) {
  const topThree = useMemo(() => {
    const sleeping = (overview?.needs_attention || [])
      .filter((x) => x.kind === "sleeping")
      .sort((a, b) => b.duration_min - a.duration_min);

    const unplanned = (incidents || [])
      .filter((x) => !x.planned)
      .sort(
        (a, b) =>
          b.cell_count - a.cell_count ||
          b.duration_min - a.duration_min ||
          a.start_slot - b.start_slot
      );

    return [...sleeping, ...unplanned].slice(0, 3);
  }, [overview, incidents]);

  if (!overview) return null;
  const h = overview.headline;

  return (
    <section aria-labelledby="overview-heading" className="overview-section">
      <h2 id="overview-heading" className="sr-only">
        Shift Overview
      </h2>

      <div className="check-first-card">
        <div className="check-first-header">Check first</div>
        <div className="check-first-list">
          {topThree.length === 0 ? (
            <div className="cf-reason">No sleeping suspects or unplanned outages detected.</div>
          ) : (
            topThree.map((item) => {
              const isSleep = item.kind === "sleeping";
              const startText = pickTzTime(item.start_utc, item.start_ist, tz);
              const shortReason = isSleep
                ? `No traffic; normally ${Math.round(item.day1_median_mb)} MB per 5 min`
                : `${item.cell_count} sector${item.cell_count > 1 ? "s" : ""} down`;
              return (
                <button
                  key={item.id}
                  type="button"
                  className="check-first-row"
                  onClick={(e) =>
                    onSelectItem(item.cells[0], item.cells, item, e.currentTarget)
                  }
                >
                  <span
                    className={`badge ${isSleep ? "badge-sleeping" : "badge-unplanned"}`}
                  >
                    {isSleep ? "◆ Sleeping" : "▲ Outage"}
                  </span>
                  <span className="cf-site">{item.site_id}</span>
                  <span className="cf-cells">{item.cells.join(", ")}</span>
                  <span className="cf-time">{startText}</span>
                  <span className="cf-dur">{formatDuration(item.duration_min)}</span>
                  <span className="cf-reason">{shortReason}</span>
                </button>
              );
            })
          )}
        </div>
      </div>

      <div className="kpi-grid">
        <button
          type="button"
          className={`kpi-card ${activeTab === "incidents" ? "is-active" : ""}`}
          onClick={() => onCardAction("unplanned")}
        >
          <span className="kpi-label">
            <span className="kpi-dot kpi-dot-danger" aria-hidden="true">▲</span>
            Unplanned Incidents
          </span>
          <span className="kpi-value">{h.unplanned_incidents}</span>
          <span className="kpi-sub">
            {h.planned_incidents} planned · View unplanned →
          </span>
        </button>

        <button
          type="button"
          className={`kpi-card ${activeTab === "attention" ? "is-active" : ""}`}
          onClick={() => onCardAction("sleeping")}
        >
          <span className="kpi-label">
            <span className="kpi-dot kpi-dot-purple" aria-hidden="true">◆</span>
            Sleeping Suspects
          </span>
          <span className="kpi-value">{h.sleeping_suspects}</span>
          <span className="kpi-sub">Healthy but silent · Inspect →</span>
        </button>

        <button
          type="button"
          className={`kpi-card ${activeTab === "timeline" ? "is-active" : ""}`}
          onClick={() => onCardAction("traffic")}
        >
          <span className="kpi-label">
            <span className="kpi-dot kpi-dot-accent" aria-hidden="true">●</span>
            Total Traffic
          </span>
          <span className="kpi-value">
            {Number(h.total_traffic_gb).toLocaleString("en-US", {
              minimumFractionDigits: 2,
              maximumFractionDigits: 2,
            })}{" "}
            GB
          </span>
          <span className="kpi-sub">480 cells · Open timeline →</span>
        </button>

        <button
          type="button"
          className="kpi-card"
          onClick={() => onCardAction("prb")}
        >
          <span className="kpi-label">
            <span className="kpi-dot kpi-dot-ok" aria-hidden="true">●</span>
            Mean PRB
          </span>
          <span className="kpi-value">{Number(h.mean_prb_pct).toFixed(2)}%</span>
          <span className="kpi-sub">Network utilisation · Open timeline →</span>
        </button>
      </div>
    </section>
  );
}
