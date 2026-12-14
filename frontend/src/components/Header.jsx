import React from "react";

export default function Header({
  handoverRef,
  liveEnabled = false,
  tz,
  onChangeTz,
  theme,
  onToggleTheme,
  onReload,
  loading,
}) {
  const isDark = theme === "dark";
  const feedText =
    tz === "IST"
      ? "2026-12-07 05:30 – 2026-12-09 05:30 IST · Day 2 starts Dec 8, 05:30 IST"
      : "2026-12-07 00:00 – 2026-12-09 00:00 UTC · Day 2 starts Dec 8, 00:00 UTC";

  return (
    <header className="topbar">
      <div className="topbar-inner">
        <div>
          <div className="brand-title-row">
            <h1>Night Shift Handover</h1>
            <span className="ref-badge">{handoverRef || "NOC-8062"}</span>
            {liveEnabled && (
              <span className="badge badge-ok" title="Live file updates active">
                ● Live
              </span>
            )}
          </div>
          <p className="feed-window">{feedText}</p>
        </div>

        <div className="topbar-actions">
          <div className="segmented" role="group" aria-label="Time zone">
            <button
              type="button"
              className={`seg-btn ${tz === "UTC" ? "active" : ""}`}
              aria-pressed={tz === "UTC"}
              onClick={() => onChangeTz("UTC")}
            >
              UTC
            </button>
            <button
              type="button"
              className={`seg-btn ${tz === "IST" ? "active" : ""}`}
              aria-pressed={tz === "IST"}
              onClick={() => onChangeTz("IST")}
            >
              IST
            </button>
          </div>

          <button
            type="button"
            className="btn"
            onClick={onReload}
            disabled={loading}
            title="Reload handover data"
          >
            <span aria-hidden="true">↻</span> {loading ? "Loading…" : "Reload"}
          </button>

          <button
            type="button"
            className="btn"
            onClick={onToggleTheme}
            aria-pressed={isDark}
          >
            <span aria-hidden="true">{isDark ? "☀" : "☾"}</span>
            <span>{isDark ? "Light" : "Dark"}</span>
          </button>
        </div>
      </div>
    </header>
  );
}
