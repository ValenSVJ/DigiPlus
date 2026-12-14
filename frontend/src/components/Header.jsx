import React from "react";

export default function Header({ handoverRef, theme, onToggleTheme, onReload, loading }) {
  const isDark = theme === "dark";
  return (
    <header className="topbar">
      <div className="topbar-inner">
        <div>
          <div className="brand-title-row">
            <h1>Night Shift Handover</h1>
            <span className="ref-badge">{handoverRef || "NOC-8062"}</span>
          </div>
          <p className="feed-window">
            Feed: 2026-12-07 00:00 – 2026-12-09 00:00 UTC · 2026-12-07 05:30 – 2026-12-09 05:30 IST · Day 2 starts slot 288 (00:00 UTC / 05:30 IST)
          </p>
        </div>
        <div className="topbar-actions">
          <button
            type="button"
            className="btn"
            onClick={onReload}
            disabled={loading}
            title="Reload handover telemetry"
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
            <span>{isDark ? "Light mode" : "Dark mode"}</span>
          </button>
        </div>
      </div>
    </header>
  );
}
