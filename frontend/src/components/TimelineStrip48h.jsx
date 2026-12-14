import React, { useMemo, useState } from "react";
import {
  DAY2_SLOT,
  TOTAL_SLOTS,
  formatDuration,
  formatSlotShort,
  pickTzTime,
} from "../utils/time";

export default function TimelineStrip48h({
  sleepingSuspects,
  incidents,
  tz,
  onSelectItem,
}) {
  const [hoverMark, setHoverMark] = useState(null);

  const unplanned = useMemo(
    () => incidents.filter((x) => !x.planned),
    [incidents]
  );
  const planned = useMemo(
    () => incidents.filter((x) => x.planned),
    [incidents]
  );

  const ticks = useMemo(
    () => [
      formatSlotShort(0, tz),
      formatSlotShort(144, tz),
      formatSlotShort(DAY2_SLOT, tz),
      formatSlotShort(432, tz),
      formatSlotShort(TOTAL_SLOTS, tz),
    ],
    [tz]
  );

  function renderLane(items, clsName, kindLabel) {
    return (
      <div className="strip-lane" aria-label={kindLabel}>
        {items.map((item) => {
          const leftPct = (item.start_slot / TOTAL_SLOTS) * 100;
          const widthPct = Math.max(0.7, (item.duration_slots / TOTAL_SLOTS) * 100);
          const startText = pickTzTime(item.start_utc, item.start_ist, tz);
          return (
            <button
              key={item.id}
              type="button"
              className={`strip-mark ${clsName}`}
              style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
              aria-label={`${kindLabel} at ${item.site_id} (${item.cells.join(", ")}), ${startText}, ${formatDuration(item.duration_min)}`}
              onMouseEnter={(e) =>
                setHoverMark({
                  item,
                  kindLabel,
                  x: Math.max(8, Math.min(window.innerWidth - 290, e.clientX + 12)),
                  y: Math.max(8, e.clientY + 14),
                })
              }
              onMouseMove={(e) =>
                setHoverMark((prev) =>
                  prev
                    ? {
                        ...prev,
                        x: Math.max(8, Math.min(window.innerWidth - 290, e.clientX + 12)),
                        y: Math.max(8, e.clientY + 14),
                      }
                    : null
                )
              }
              onMouseLeave={() => setHoverMark(null)}
              onClick={(e) => {
                setHoverMark(null);
                onSelectItem(item.cells[0], item.cells, item, e.currentTarget);
              }}
            />
          );
        })}
      </div>
    );
  }

  return (
    <section aria-label="48-hour event strip" className="strip-card">
      <div className="strip-head">
        <span className="strip-title">48-Hour Event Strip</span>
        <div className="strip-legend">
          <span className="strip-leg-item">
            <span className="strip-dot strip-dot-sleep" aria-hidden="true" /> Sleeping ({sleepingSuspects.length})
          </span>
          <span className="strip-leg-item">
            <span className="strip-dot strip-dot-unplanned" aria-hidden="true" /> Unplanned ({unplanned.length})
          </span>
          <span className="strip-leg-item">
            <span className="strip-dot strip-dot-planned" aria-hidden="true" /> Planned ({planned.length})
          </span>
        </div>
      </div>

      <div className="strip-track-wrap">
        <div className="strip-day2-line" aria-hidden="true" />
        <span className="strip-day2-tag" aria-hidden="true">Day 2</span>
        {renderLane(sleepingSuspects, "strip-mark-sleep", "Sleeping suspect")}
        {renderLane(unplanned, "strip-mark-unplanned", "Unplanned outage")}
        {renderLane(planned, "strip-mark-planned", "Planned outage")}
      </div>

      <div className="strip-axis" aria-hidden="true">
        {ticks.map((lbl, idx) => (
          <span key={idx}>{lbl}</span>
        ))}
      </div>

      {hoverMark && (
        <div
          className="tooltip"
          role="tooltip"
          style={{ left: hoverMark.x, top: hoverMark.y }}
        >
          <div className="tooltip-title">
            {hoverMark.kindLabel} · {hoverMark.item.site_id}
          </div>
          <div className="tooltip-row">
            Cells: {hoverMark.item.cells.join(", ")}
          </div>
          <div className="tooltip-row">
            {pickTzTime(hoverMark.item.start_utc, hoverMark.item.start_ist, tz)} ·{" "}
            {formatDuration(hoverMark.item.duration_min)}
          </div>
        </div>
      )}
    </section>
  );
}
