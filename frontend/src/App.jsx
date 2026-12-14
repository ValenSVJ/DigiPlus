import React, { useCallback, useEffect, useRef, useState } from "react";
import AttentionTab from "./components/AttentionTab";
import DetailDrawer from "./components/DetailDrawer";
import Header from "./components/Header";
import IncidentsTab from "./components/IncidentsTab";
import MaintenanceTab from "./components/MaintenanceTab";
import OverviewStrip from "./components/OverviewStrip";
import TimelineTab from "./components/TimelineTab";

const TABS = [
  { id: "attention", label: "Attention" },
  { id: "timeline", label: "Timeline" },
  { id: "incidents", label: "Incidents" },
  { id: "maintenance", label: "Maintenance" },
];

export default function App() {
  const [theme, setTheme] = useState(() => {
    const saved = localStorage.getItem("noc_theme");
    return saved === "light" || saved === "dark" ? saved : "dark";
  });
  const [activeTab, setActiveTab] = useState("attention");
  const [overview, setOverview] = useState(null);
  const [timeline, setTimeline] = useState(null);
  const [incidents, setIncidents] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [drawerContext, setDrawerContext] = useState(null);

  const lastFocusedRef = useRef(null);

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem("noc_theme", theme);
  }, [theme]);

  const loadAll = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [ovRes, tlRes, incRes] = await Promise.all([
        fetch("/api/overview"),
        fetch("/api/timeline"),
        fetch("/api/incidents"),
      ]);
      if (!ovRes.ok || !tlRes.ok || !incRes.ok) {
        throw new Error("API request failed");
      }
      const [ov, tl, inc] = await Promise.all([
        ovRes.json(),
        tlRes.json(),
        incRes.json(),
      ]);
      setOverview(ov);
      setTimeline(tl);
      setIncidents(inc.incidents || []);
    } catch (err) {
      setError(err.message || "Failed to load handover data");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  function openDetail(cellId, cells, activeProblem, triggerEl) {
    lastFocusedRef.current = triggerEl || document.activeElement;
    setDrawerContext({
      cellId,
      cells: cells && cells.length ? cells : [cellId],
      activeProblem: activeProblem || null,
    });
  }

  function closeDetail() {
    setDrawerContext(null);
    const el = lastFocusedRef.current;
    if (el && typeof el.focus === "function") {
      requestAnimationFrame(() => el.focus());
    }
  }

  function switchDrawerCell(nextCellId) {
    setDrawerContext((prev) => (prev ? { ...prev, cellId: nextCellId } : null));
  }

  function handleTabKeyDown(e, idx) {
    if (e.key === "ArrowRight") {
      e.preventDefault();
      setActiveTab(TABS[(idx + 1) % TABS.length].id);
    } else if (e.key === "ArrowLeft") {
      e.preventDefault();
      setActiveTab(TABS[(idx - 1 + TABS.length) % TABS.length].id);
    }
  }

  const attentionItems = overview?.needs_attention || [];
  const maintWindows = overview?.maintenance_windows || [];

  const tabCounts = {
    attention: attentionItems.length,
    timeline: timeline?.rows?.length || 0,
    incidents: incidents.length,
    maintenance: maintWindows.length,
  };

  return (
    <>
      <a className="skip-link" href="#main-content">
        Skip to main content
      </a>

      <Header
        handoverRef={overview?.handover_ref || "NOC-8062"}
        theme={theme}
        onToggleTheme={() => setTheme((t) => (t === "dark" ? "light" : "dark"))}
        onReload={loadAll}
        loading={loading}
      />

      <main id="main-content" className="container">
        {loading && !overview && (
          <div className="status-banner status-loading" role="status" aria-live="polite">
            Loading handover telemetry and cell timeline…
          </div>
        )}

        {error && (
          <div className="status-banner status-error" role="alert">
            <span>Unable to load console data ({error}).</span>
            <button type="button" className="btn btn-sm" onClick={loadAll}>
              Retry
            </button>
          </div>
        )}

        {overview && (
          <>
            <OverviewStrip overview={overview} />

            <nav className="nav-tabs" role="tablist" aria-label="Console views">
              {TABS.map((tab, idx) => {
                const selected = activeTab === tab.id;
                return (
                  <button
                    key={tab.id}
                    id={`tab-${tab.id}`}
                    type="button"
                    role="tab"
                    aria-selected={selected}
                    aria-controls={`panel-${tab.id}`}
                    tabIndex={selected ? 0 : -1}
                    className={`nav-tab ${selected ? "active" : ""}`}
                    onClick={() => setActiveTab(tab.id)}
                    onKeyDown={(e) => handleTabKeyDown(e, idx)}
                  >
                    <span>{tab.label}</span>
                    <span className="nav-tab-count">{tabCounts[tab.id]}</span>
                  </button>
                );
              })}
            </nav>

            {activeTab === "attention" && (
              <AttentionTab items={attentionItems} onSelect={openDetail} />
            )}

            {activeTab === "timeline" && (
              <TimelineTab
                timeline={timeline}
                incidents={incidents}
                attentionItems={attentionItems}
                theme={theme}
                onSelectCell={openDetail}
              />
            )}

            {activeTab === "incidents" && (
              <IncidentsTab incidents={incidents} onSelect={openDetail} />
            )}

            {activeTab === "maintenance" && (
              <MaintenanceTab windows={maintWindows} />
            )}
          </>
        )}
      </main>

      {drawerContext && (
        <DetailDrawer
          context={drawerContext}
          theme={theme}
          onClose={closeDetail}
          onSwitchCell={switchDrawerCell}
        />
      )}
    </>
  );
}
