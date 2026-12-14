import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  DAY2_SLOT,
  STATE_LABELS,
  TOTAL_SLOTS,
  cssVar,
  formatSlotShort,
  formatSlotTime,
} from "../utils/time";

const ROW_H = 18;
const SLOT_W = 2;

export default function TimelineTab({
  timeline,
  incidents,
  attentionItems,
  searchQuery,
  problemOnly,
  onToggleProblemOnly,
  onClearSearch,
  tz,
  theme,
  onSelectCell,
}) {
  const [hoverInfo, setHoverInfo] = useState(null);
  const axisRef = useRef(null);
  const canvasRef = useRef(null);

  const allRows = timeline ? timeline.rows : [];

  const filteredRows = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return allRows.filter((row) => {
      if (problemOnly && !row.is_problem) return false;
      if (!q) return true;
      return (
        row.cell_id.toLowerCase().includes(q) ||
        row.site_id.toLowerCase().includes(q) ||
        row.cluster.toLowerCase().includes(q) ||
        row.vendor.toLowerCase().includes(q)
      );
    });
  }, [allRows, problemOnly, searchQuery]);

  function findRowProblem(row) {
    const sus = attentionItems.find(
      (item) => item.kind === "sleeping" && item.cell_id === row.cell_id
    );
    if (sus) return sus;
    return incidents.find((inc) => inc.cells.includes(row.cell_id)) || null;
  }

  function handleSelectRow(row, triggerEl) {
    const prob = findRowProblem(row);
    const cells = prob ? prob.cells : [row.cell_id];
    onSelectCell(row.cell_id, cells, prob, triggerEl);
  }

  useEffect(() => {
    const canvas = axisRef.current;
    if (!canvas || filteredRows.length === 0) return;

    const width = TOTAL_SLOTS * SLOT_W;
    const height = 36;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = width * dpr;
    canvas.height = height * dpr;
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;

    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    const textColor = cssVar("--text-muted");
    const strongColor = cssVar("--tl-divider");
    const gridColor = cssVar("--border");

    ctx.font = "10px ui-monospace, SFMono-Regular, Menlo, monospace";
    ctx.textBaseline = "middle";

    for (let s = 0; s <= TOTAL_SLOTS; s += 72) {
      const x = Math.min(width - 1, s * SLOT_W);
      ctx.strokeStyle = s === DAY2_SLOT ? strongColor : gridColor;
      ctx.lineWidth = s === DAY2_SLOT ? 2 : 1;
      ctx.beginPath();
      ctx.moveTo(x + 0.5, 0);
      ctx.lineTo(x + 0.5, height);
      ctx.stroke();

      if (s < TOTAL_SLOTS) {
        const label = formatSlotShort(s, tz);
        ctx.fillStyle = s === DAY2_SLOT ? strongColor : textColor;
        ctx.fillText(s === DAY2_SLOT ? `Day 2 · ${label}` : label, x + 5, height / 2);
      }
    }
  }, [filteredRows.length, theme, tz]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || filteredRows.length === 0) return;

    const width = TOTAL_SLOTS * SLOT_W;
    const height = filteredRows.length * ROW_H;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = width * dpr;
    canvas.height = height * dpr;
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;

    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    const palette = {
      0: cssVar("--tl-missing"),
      1: cssVar("--tl-up"),
      2: cssVar("--tl-down"),
      3: cssVar("--tl-sleep"),
      4: cssVar("--tl-decomm"),
    };
    const maintFill = cssVar("--tl-maint");
    const maintBorder = cssVar("--tl-maint-border");
    const siteBorder = cssVar("--border-strong");
    const gridColor = cssVar("--tl-grid");
    const dividerColor = cssVar("--tl-divider");

    let prevSite = null;
    for (let r = 0; r < filteredRows.length; r++) {
      const row = filteredRows[r];
      const y = r * ROW_H;
      const states = row.states;

      let runStart = 0;
      let runState = states[0];
      for (let s = 1; s <= TOTAL_SLOTS; s++) {
        const st = s < TOTAL_SLOTS ? states[s] : -1;
        if (st !== runState) {
          ctx.fillStyle = palette[runState] || palette[0];
          ctx.fillRect(runStart * SLOT_W, y + 1, (s - runStart) * SLOT_W, ROW_H - 2);
          runStart = s;
          runState = st;
        }
      }

      if (row.maint && row.maint.length) {
        for (const [mStart, mEnd] of row.maint) {
          const mx = mStart * SLOT_W;
          const mw = Math.max(2, (mEnd - mStart) * SLOT_W);
          ctx.fillStyle = maintFill;
          ctx.fillRect(mx, y, mw, ROW_H);
          ctx.strokeStyle = maintBorder;
          ctx.lineWidth = 1;
          ctx.strokeRect(mx + 0.5, y + 0.5, mw - 1, ROW_H - 1);
        }
      }

      if (prevSite !== null && row.site_id !== prevSite) {
        ctx.strokeStyle = siteBorder;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(0, y + 0.5);
        ctx.lineTo(width, y + 0.5);
        ctx.stroke();
      }
      prevSite = row.site_id;
    }

    for (let s = 72; s < TOTAL_SLOTS; s += 72) {
      const x = s * SLOT_W + 0.5;
      if (s === DAY2_SLOT) {
        ctx.save();
        ctx.strokeStyle = dividerColor;
        ctx.lineWidth = 2;
        ctx.setLineDash([4, 3]);
        ctx.beginPath();
        ctx.moveTo(x, 0);
        ctx.lineTo(x, height);
        ctx.stroke();
        ctx.restore();
      } else {
        ctx.strokeStyle = gridColor;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(x, 0);
        ctx.lineTo(x, height);
        ctx.stroke();
      }
    }
  }, [filteredRows, theme]);

  function handleCanvasMouseMove(e) {
    if (!filteredRows.length || !canvasRef.current) return;
    const rect = canvasRef.current.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const y = e.clientY - rect.top;
    const slotIdx = Math.max(0, Math.min(TOTAL_SLOTS - 1, Math.floor(x / SLOT_W)));
    const rowIdx = Math.max(0, Math.min(filteredRows.length - 1, Math.floor(y / ROW_H)));
    const row = filteredRows[rowIdx];
    const st = row.states[slotIdx];
    const maintMatch = (row.maint || []).find(([a, b]) => slotIdx >= a && slotIdx < b);

    setHoverInfo({
      x: Math.max(8, Math.min(window.innerWidth - 300, e.clientX + 14)),
      y: Math.max(8, Math.min(window.innerHeight - 130, e.clientY + 14)),
      row,
      dayLabel: slotIdx >= DAY2_SLOT ? "Day 2" : "Day 1",
      timeText: formatSlotTime(slotIdx, tz),
      statusLabel: STATE_LABELS[st] || "Unknown",
      maintTicket: maintMatch ? maintMatch[2] : null,
    });
  }

  function handleCanvasClick(e) {
    if (!filteredRows.length || !canvasRef.current) return;
    const rect = canvasRef.current.getBoundingClientRect();
    const y = e.clientY - rect.top;
    const rowIdx = Math.max(0, Math.min(filteredRows.length - 1, Math.floor(y / ROW_H)));
    handleSelectRow(filteredRows[rowIdx], canvasRef.current);
  }

  let prevLabelSite = null;

  return (
    <section
      id="panel-timeline"
      role="tabpanel"
      aria-labelledby="tab-timeline"
      className="panel"
    >
      <div className="panel-header">
        <div>
          <h2>Network Availability Timeline ({allRows.length} Cells · 48 Hours)</h2>
          <p className="panel-subtitle">
            Grouped by site. Shaded tan bands show approved maintenance windows; dashed line marks Day 2.
          </p>
        </div>
        <div className="timeline-controls">
          <label className="toggle-check" htmlFor="problem-only-toggle">
            <input
              id="problem-only-toggle"
              type="checkbox"
              checked={problemOnly}
              onChange={(e) => onToggleProblemOnly(e.target.checked)}
            />
            <span>Problem cells only</span>
          </label>
          <span className="count-pill">
            {filteredRows.length} / {allRows.length} cells
          </span>
        </div>
      </div>

      <div className="legend" role="list" aria-label="Timeline status legend">
        <span className="legend-item" role="listitem">
          <span className="swatch swatch-up" aria-hidden="true">●</span> Up
        </span>
        <span className="legend-item" role="listitem">
          <span className="swatch swatch-down" aria-hidden="true">▲</span> Down
        </span>
        <span className="legend-item" role="listitem">
          <span className="swatch swatch-missing" aria-hidden="true">◌</span> Missing data
        </span>
        <span className="legend-item" role="listitem">
          <span className="swatch swatch-sleeping" aria-hidden="true">◆</span> Sleeping suspect
        </span>
        <span className="legend-item" role="listitem">
          <span className="swatch swatch-decomm" aria-hidden="true">×</span> Decommissioned
        </span>
        <span className="legend-item" role="listitem">
          <span className="swatch swatch-maint" aria-hidden="true">▒</span> Maintenance window
        </span>
      </div>

      {filteredRows.length === 0 ? (
        <div className="empty-state">
          <p>No cells match the current filter.</p>
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => {
              onClearSearch();
              onToggleProblemOnly(false);
            }}
          >
            Show all cells
          </button>
        </div>
      ) : (
        <div
          className="timeline-viewport"
          tabIndex={0}
          aria-label="Cell availability timeline"
        >
          <div className="timeline-sticky-top">
            <div className="timeline-corner">Cell / Site</div>
            <canvas ref={axisRef} className="timeline-axis" height={36} />
          </div>
          <div className="timeline-body">
            <div className="timeline-labels" role="list">
              {filteredRows.map((row) => {
                const isSiteStart = prevLabelSite !== null && row.site_id !== prevLabelSite;
                prevLabelSite = row.site_id;
                let glyph = <span className="tl-glyph tl-glyph-ok" aria-hidden="true">●</span>;
                if (row.is_sleeping) {
                  glyph = <span className="tl-glyph tl-glyph-sleep" aria-hidden="true">◆</span>;
                } else if (row.has_unplanned) {
                  glyph = <span className="tl-glyph tl-glyph-down" aria-hidden="true">▲</span>;
                } else if (row.is_problem) {
                  glyph = <span className="tl-glyph tl-glyph-planned" aria-hidden="true">▒</span>;
                } else if (row.is_decommissioned) {
                  glyph = <span className="tl-glyph tl-glyph-decomm" aria-hidden="true">×</span>;
                }

                return (
                  <button
                    key={row.cell_id}
                    type="button"
                    role="listitem"
                    className={`tl-row-btn ${isSiteStart ? "site-start" : ""}`}
                    title={`${row.cell_id} (${row.vendor}, ${row.band_mhz} MHz)`}
                    onClick={(e) => handleSelectRow(row, e.currentTarget)}
                  >
                    <span>
                      {glyph}
                      {row.cell_id}
                    </span>
                    <span className="tl-row-meta">
                      {row.vendor[0]}
                      {row.band_mhz}
                    </span>
                  </button>
                );
              })}
            </div>
            <canvas
              ref={canvasRef}
              className="timeline-canvas"
              onMouseMove={handleCanvasMouseMove}
              onMouseLeave={() => setHoverInfo(null)}
              onClick={handleCanvasClick}
            />
          </div>
        </div>
      )}

      {hoverInfo && (
        <div
          className="tooltip"
          role="tooltip"
          style={{ left: hoverInfo.x, top: hoverInfo.y }}
        >
          <div className="tooltip-title">
            {hoverInfo.row.cell_id} ({hoverInfo.row.site_id})
          </div>
          <div className="tooltip-row">
            {hoverInfo.row.cluster} · {hoverInfo.row.vendor} · {hoverInfo.row.band_mhz} MHz
          </div>
          <div className="tooltip-row">
            {hoverInfo.dayLabel} · {hoverInfo.timeText}
          </div>
          <div className="tooltip-row">
            Status: <strong>{hoverInfo.statusLabel}</strong>
          </div>
          {hoverInfo.maintTicket && (
            <div className="tooltip-row">Maintenance: {hoverInfo.maintTicket}</div>
          )}
        </div>
      )}
    </section>
  );
}
