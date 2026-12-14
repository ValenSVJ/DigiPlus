import React from "react";

export default function OverviewStrip({ overview }) {
  if (!overview) return null;
  const h = overview.headline;
  const ans = overview.answers;

  return (
    <section aria-labelledby="overview-heading" className="overview-section">
      <h2 id="overview-heading" className="sr-only">
        Shift Overview
      </h2>
      <div className="summary-callout">{overview.summary_sentence}</div>
      <div className="kpi-grid">
        <article className="kpi-card">
          <div className="kpi-label">
            <span className="kpi-dot kpi-dot-danger" aria-hidden="true">▲</span>
            Unplanned Incidents
          </div>
          <div className="kpi-value">{h.unplanned_incidents}</div>
          <div className="kpi-sub">{h.planned_incidents} planned maintenance excluded</div>
        </article>

        <article className="kpi-card">
          <div className="kpi-label">
            <span className="kpi-dot kpi-dot-purple" aria-hidden="true">◆</span>
            Sleeping Suspects
          </div>
          <div className="kpi-value">{h.sleeping_suspects}</div>
          <div className="kpi-sub">Available with ~0 traffic vs Day 1</div>
        </article>

        <article className="kpi-card">
          <div className="kpi-label">
            <span className="kpi-dot kpi-dot-accent" aria-hidden="true">●</span>
            Total Traffic
          </div>
          <div className="kpi-value">
            {Number(h.total_traffic_gb).toLocaleString("en-US", {
              minimumFractionDigits: 2,
              maximumFractionDigits: 2,
            })}{" "}
            GB
          </div>
          <div className="kpi-sub">
            {ans.A1.toLocaleString("en-US")} clean readings (R1/R3)
          </div>
        </article>

        <article className="kpi-card">
          <div className="kpi-label">
            <span className="kpi-dot kpi-dot-ok" aria-hidden="true">●</span>
            Mean PRB
          </div>
          <div className="kpi-value">{Number(h.mean_prb_pct).toFixed(2)}%</div>
          <div className="kpi-sub">CHARLIE 0–1 ratio auto-scaled to %</div>
        </article>
      </div>
    </section>
  );
}
