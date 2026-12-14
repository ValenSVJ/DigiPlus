import React, { useEffect, useRef, useState } from "react";
import {
  DAY2_SLOT,
  cssVar,
  formatDuration,
  slotTimeOfDayLabel,
} from "../utils/time";

function getShadedRanges(prob) {
  if (!prob) return [];
  const a = prob.start_slot;
  const b = prob.end_slot;
  const ranges = [];
  if (a < DAY2_SLOT) {
    ranges.push({
      start: Math.max(0, a),
      end: Math.min(DAY2_SLOT - 1, b),
      dayLabel: "Day 1",
    });
  }
  if (b >= DAY2_SLOT) {
    ranges.push({
      start: Math.max(0, a - DAY2_SLOT),
      end: Math.min(DAY2_SLOT - 1, b - DAY2_SLOT),
      dayLabel: "Day 2",
    });
  }
  return ranges;
}

export default function DetailDrawer({ context, theme, onClose, onSwitchCell }) {
  const [cellData, setCellData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [chartHover, setChartHover] = useState(null);

  const closeBtnRef = useRef(null);
  const chartRef = useRef(null);
  const geomRef = useRef(null);

  const cellId = context?.cellId;

  useEffect(() => {
    if (closeBtnRef.current) {
      closeBtnRef.current.focus();
    }
  }, [context?.cellId]);

  useEffect(() => {
    function handleKeyDown(e) {
      if (e.key === "Escape") {
        onClose();
      }
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [onClose]);

  useEffect(() => {
    if (!cellId) return;
    let cancelled = false;
    setLoading(true);
    setError(null);
    setChartHover(null);

    fetch(`/api/cell/${encodeURIComponent(cellId)}`)
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.json();
      })
      .then((data) => {
        if (!cancelled) {
          setCellData(data);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setError(err.message);
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [cellId]);

  const activeProblem =
    context?.activeProblem ||
    cellData?.sleeping?.[0] ||
    cellData?.incidents?.[0] ||
    null;

  // Draw Day 1 vs Day 2 chart with shaded & day-labelled problem period
  useEffect(() => {
    const canvas = chartRef.current;
    if (!canvas || !cellData) return;

    const d1 = cellData.day1_traffic_mb;
    const d2 = cellData.day2_traffic_mb;
    const width = 680;
    const height = 285;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = width * dpr;
    canvas.height = height * dpr;

    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    const pad = { top: 24, right: 16, bottom: 44, left: 56 };
    const plotW = width - pad.left - pad.right;
    const plotH = height - pad.top - pad.bottom;

    let maxVal = 10;
    for (let i = 0; i < DAY2_SLOT; i++) {
      if (d1[i] !== null && d1[i] > maxVal) maxVal = d1[i];
      if (d2[i] !== null && d2[i] > maxVal) maxVal = d2[i];
    }
    const yMax = Math.ceil((maxVal * 1.12) / 50) * 50 || 50;

    const xFor = (i) => pad.left + (i / (DAY2_SLOT - 1)) * plotW;
    const yFor = (v) => pad.top + plotH - (v / yMax) * plotH;

    // Horizontal grid & Y labels
    const gridColor = cssVar("--border");
    const textColor = cssVar("--text-muted");
    ctx.font = "10px ui-monospace, SFMono-Regular, Menlo, monospace";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let t = 0; t <= 4; t++) {
      const val = (yMax * t) / 4;
      const y = yFor(val);
      ctx.strokeStyle = gridColor;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(pad.left + plotW, y);
      ctx.stroke();
      ctx.fillStyle = textColor;
      ctx.fillText(`${Math.round(val)} MB`, pad.left - 6, y);
    }

    // X ticks every 4 hours
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    for (let s = 0; s < DAY2_SLOT; s += 48) {
      const x = xFor(s);
      const lbl = slotTimeOfDayLabel(s);
      ctx.strokeStyle = gridColor;
      ctx.beginPath();
      ctx.moveTo(x, pad.top);
      ctx.lineTo(x, pad.top + plotH);
      ctx.stroke();
      ctx.fillStyle = textColor;
      ctx.fillText(lbl.utc.replace(" UTC", "Z"), x, pad.top + plotH + 6);
      ctx.fillText(lbl.ist, x, pad.top + plotH + 20);
    }

    // Shaded problem period with explicit Day label
    const shaded = getShadedRanges(activeProblem);
    const isSleep = activeProblem?.kind === "sleeping";
    const isPlanned = Boolean(activeProblem?.planned);
    const shadeFill = isSleep
      ? cssVar("--purple-bg")
      : isPlanned
      ? cssVar("--warn-bg")
      : cssVar("--danger-bg");
    const shadeBorder = isSleep
      ? cssVar("--purple")
      : isPlanned
      ? cssVar("--warn")
      : cssVar("--danger");
    const kindWord = isSleep ? "Sleeping" : isPlanned ? "Planned" : "Outage";

    for (const rng of shaded) {
      const sx0 = xFor(rng.start);
      const sx1 = Math.max(sx0 + 3, xFor(rng.end));
      ctx.fillStyle = shadeFill;
      ctx.fillRect(sx0, pad.top, sx1 - sx0, plotH);
      ctx.strokeStyle = shadeBorder;
      ctx.lineWidth = 1.25;
      ctx.beginPath();
      ctx.moveTo(sx0, pad.top);
      ctx.lineTo(sx0, pad.top + plotH);
      ctx.moveTo(sx1, pad.top);
      ctx.lineTo(sx1, pad.top + plotH);
      ctx.stroke();

      // Label shaded window with its day directly on the chart
      const tag = `${rng.dayLabel} · ${kindWord}`;
      ctx.font = "bold 10px ui-monospace, SFMono-Regular, Menlo, monospace";
      const textW = ctx.measureText(tag).width + 10;
      const midX = (sx0 + sx1) / 2;
      const boxX = Math.max(pad.left + 2, Math.min(pad.left + plotW - textW - 2, midX - textW / 2));
      ctx.fillStyle = shadeBorder;
      ctx.fillRect(boxX, 4, textW, 16);
      ctx.fillStyle = "#ffffff";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(tag, boxX + textW / 2, 12);
    }

    // Lines
    const drawSeries = (arr, color, dashed, lineWidth) => {
      ctx.save();
      ctx.strokeStyle = color;
      ctx.lineWidth = lineWidth;
      if (dashed) ctx.setLineDash([5, 4]);
      ctx.beginPath();
      let started = false;
      for (let i = 0; i < arr.length; i++) {
        const v = arr[i];
        if (v === null || v === undefined) {
          started = false;
          continue;
        }
        const x = xFor(i);
        const y = yFor(v);
        if (!started) {
          ctx.moveTo(x, y);
          started = true;
        } else {
          ctx.lineTo(x, y);
        }
      }
      ctx.stroke();
      ctx.restore();
    };

    drawSeries(d1, cssVar("--text-muted"), true, 1.75);
    drawSeries(d2, cssVar("--accent"), false, 2.25);

    geomRef.current = { pad, plotW, width };
  }, [cellData, activeProblem, theme]);

  function handleChartMouseMove(e) {
    if (!chartRef.current || !cellData || !geomRef.current) return;
    const rect = chartRef.current.getBoundingClientRect();
    const { pad, plotW, width } = geomRef.current;
    const x = (e.clientX - rect.left) * (width / rect.width);
    if (x < pad.left || x > pad.left + plotW) {
      setChartHover(null);
      return;
    }
    const idx = Math.max(
      0,
      Math.min(DAY2_SLOT - 1, Math.round(((x - pad.left) / plotW) * (DAY2_SLOT - 1)))
    );
    const s2 = idx + DAY2_SLOT;
    setChartHover({
      x: Math.max(8, Math.min(window.innerWidth - 290, e.clientX + 14)),
      y: Math.max(8, Math.min(window.innerHeight - 110, e.clientY + 14)),
      lbl: slotTimeOfDayLabel(idx),
      d1: cellData.day1_traffic_mb[idx],
      d2: cellData.day2_traffic_mb[idx],
      prb2: cellData.series.prb[s2],
      rrc2: cellData.series.rrc_conn[s2],
    });
  }

  if (!context) return null;

  const cell = cellData?.cell;
  const hasSleeping = Boolean(
    cell?.is_sleeping ||
      cellData?.sleeping?.length > 0 ||
      activeProblem?.kind === "sleeping"
  );
  const hasUnplanned = Boolean(
    cell?.has_unplanned ||
      cellData?.incidents?.some((i) => !i.planned) ||
      (activeProblem && activeProblem.kind !== "sleeping" && !activeProblem.planned)
  );
  const hasPlanned = Boolean(
    cellData?.incidents?.some((i) => i.planned) || activeProblem?.planned
  );
  const isDecomm = Boolean(cell?.is_decommissioned);

  const downCount = cellData
    ? (cellData.series.avail_sec || []).filter((v) => v === 0).length
    : 0;
  const missingCount = cellData
    ? (cellData.series.avail_sec || []).filter((v) => v === null).length
    : 0;

  return (
    <>
      <div className="drawer-backdrop" onClick={onClose} aria-hidden="true" />
      <aside
        className="drawer"
        role="dialog"
        aria-modal="true"
        aria-labelledby="drawer-title"
      >
        <div className="drawer-header">
          <div>
            <div className="drawer-badges">
              {hasSleeping && (
                <span className="badge badge-sleeping">◆ Sleeping suspect</span>
              )}
              {hasUnplanned && (
                <span className="badge badge-unplanned">▲ Unplanned outage</span>
              )}
              {hasPlanned && (
                <span className="badge badge-planned">▒ Planned outage</span>
              )}
              {isDecomm && (
                <span className="badge badge-neutral">× Decommissioned</span>
              )}
              {!hasSleeping && !hasUnplanned && !hasPlanned && !isDecomm && cell && (
                <span className="badge badge-ok">● Normal</span>
              )}
            </div>
            <h2 id="drawer-title">
              {cell ? `${cell.cell_id} — ${cell.site_id}` : context.cellId}
            </h2>
            {cell && (
              <p className="drawer-meta">
                Cluster {cell.cluster} · Vendor {cell.vendor} · {cell.band_mhz} MHz · Status: {cell.status}
                {cell.decommissioned_at ? ` (${cell.decommissioned_at})` : ""}
              </p>
            )}
          </div>
          <button
            ref={closeBtnRef}
            type="button"
            className="btn"
            onClick={onClose}
          >
            Close (Esc)
          </button>
        </div>

        <div className="drawer-body">
          {context.cells && context.cells.length > 1 && (
            <div className="cell-tabs" role="tablist" aria-label="Affected cells">
              {context.cells.map((cid) => (
                <button
                  key={cid}
                  type="button"
                  role="tab"
                  aria-selected={cid === context.cellId}
                  className={`tab-btn ${cid === context.cellId ? "active" : ""}`}
                  onClick={() => onSwitchCell(cid)}
                >
                  {cid}
                </button>
              ))}
            </div>
          )}

          {activeProblem && (
            <div className="problem-box">
              <strong>
                {activeProblem.kind === "sleeping"
                  ? "◆ Sleeping Suspect"
                  : activeProblem.planned
                  ? `▒ Planned Outage (${activeProblem.ticket})`
                  : "▲ Unplanned Outage"}{" "}
                · {formatDuration(activeProblem.duration_min)} ({activeProblem.duration_slots} slots)
              </strong>
              <div className="mono" style={{ fontSize: "0.76rem", marginBottom: "4px" }}>
                {activeProblem.start_utc} → {activeProblem.end_utc}
                <br />
                {activeProblem.start_ist} → {activeProblem.end_ist}
              </div>
              <div>{activeProblem.reason}</div>
            </div>
          )}

          {loading && (
            <div className="status-banner status-loading" role="status">
              Loading cell telemetry…
            </div>
          )}
          {error && (
            <div className="status-banner status-error" role="alert">
              Failed to load cell telemetry: {error}
            </div>
          )}

          {cellData && (
            <>
              <div className="chart-card">
                <div className="chart-header">
                  <div>
                    <h3>Day 1 vs Day 2 Traffic Overlay</h3>
                    <p className="chart-sub">
                      5-minute downlink volume (MB) by time of day (UTC &amp; IST)
                    </p>
                  </div>
                  <div className="chart-legend">
                    <span className="chart-leg-item">
                      <span className="leg-line leg-d1" /> Day 1 (Dec 7 UTC)
                    </span>
                    <span className="chart-leg-item">
                      <span className="leg-line leg-d2" /> Day 2 (Dec 8 UTC)
                    </span>
                    <span className="chart-leg-item">
                      <span className="leg-shade" /> Problem period
                    </span>
                  </div>
                </div>
                <div className="chart-canvas-wrap">
                  <canvas
                    ref={chartRef}
                    className="detail-chart"
                    width={680}
                    height={285}
                    onMouseMove={handleChartMouseMove}
                    onMouseLeave={() => setChartHover(null)}
                  />
                </div>
              </div>

              <div className="detail-stats-grid">
                <div className="stat-mini">
                  <div className="stat-mini-label">48h Traffic</div>
                  <div className="stat-mini-val">{cell.traffic_gb.toFixed(2)} GB</div>
                </div>
                <div className="stat-mini">
                  <div className="stat-mini-label">Mean PRB</div>
                  <div className="stat-mini-val">{cell.mean_prb.toFixed(2)}%</div>
                </div>
                <div className="stat-mini">
                  <div className="stat-mini-label">Down Slots</div>
                  <div className="stat-mini-val">
                    {downCount} ({downCount * 5}m)
                  </div>
                </div>
                <div className="stat-mini">
                  <div className="stat-mini-label">Missing Slots</div>
                  <div className="stat-mini-val">{missingCount}</div>
                </div>
              </div>

              <div className="detail-events-list">
                {cellData.sleeping.map((s) => (
                  <div key={s.id} className="detail-event-item">
                    <strong>Sleeping Suspect:</strong> {s.start_utc} ({s.start_ist}) ·{" "}
                    {formatDuration(s.duration_min)} — {s.reason}
                  </div>
                ))}
                {cellData.incidents.map((inc) => (
                  <div key={inc.id} className="detail-event-item">
                    <strong>
                      {inc.planned ? "Planned Outage" : "Unplanned Outage"} ({inc.id}):
                    </strong>{" "}
                    {inc.start_utc} ({inc.start_ist}) · {formatDuration(inc.duration_min)} —{" "}
                    {inc.reason}
                  </div>
                ))}
                {cellData.maintenance_windows.map((w) => (
                  <div key={w.ticket} className="detail-event-item">
                    <strong>Approved Maintenance ({w.ticket}):</strong> {w.activity} ·{" "}
                    {w.start_utc} / {w.start_ist} (
                    {w.matched_incident ? "outage matched" : "no outage observed"})
                  </div>
                ))}
              </div>
            </>
          )}
        </div>
      </aside>

      {chartHover && (
        <div
          className="tooltip"
          role="tooltip"
          style={{ left: chartHover.x, top: chartHover.y }}
        >
          <div className="tooltip-title">
            {chartHover.lbl.utc} / {chartHover.lbl.ist}
          </div>
          <div className="tooltip-row">
            Day 1 traffic: {chartHover.d1 !== null ? `${chartHover.d1.toFixed(1)} MB` : "missing"}
          </div>
          <div className="tooltip-row">
            Day 2 traffic: {chartHover.d2 !== null ? `${chartHover.d2.toFixed(1)} MB` : "missing"}
          </div>
          <div className="tooltip-row">
            Day 2 PRB: {chartHover.prb2 !== null ? `${chartHover.prb2.toFixed(1)}%` : "—"} · RRC:{" "}
            {chartHover.rrc2 !== null ? chartHover.rrc2 : "—"}
          </div>
        </div>
      )}
    </>
  );
}
