(() => {
  "use strict";

  const FEED_START_MS = Date.UTC(2026, 11, 7, 0, 0, 0); // 2026-12-07T00:00:00Z
  const SLOT_MS = 300_000;
  const IST_OFFSET_MS = 5.5 * 3600_000;
  const TOTAL_SLOTS = 576;
  const DAY2_SLOT = 288;
  const ROW_H = 18;
  const SLOT_W = 2; // 576 * 2 = 1152px canvas width

  const STATE_LABELS = {
    0: "Missing row",
    1: "Up",
    2: "Down (avail_sec = 0)",
    3: "Sleeping suspect",
    4: "Decommissioned",
  };

  const state = {
    overview: null,
    timeline: null,
    incidents: [],
    maintenance: [],
    attentionShowAll: false,
    incidentFilter: "all",
    incidentSort: { key: "severity_score", dir: "desc" },
    filteredTimelineRows: [],
    drawerContext: null, // { cellId, cells, activeProblem, cellData }
    lastFocusedEl: null,
  };

  const $ = (id) => document.getElementById(id);

  function pad2(n) {
    return String(n).padStart(2, "0");
  }

  function formatUtcFromMs(ms) {
    const d = new Date(ms);
    return (
      `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())} ` +
      `${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())} UTC`
    );
  }

  function formatIstFromMs(ms) {
    const d = new Date(ms + IST_OFFSET_MS);
    return (
      `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())} ` +
      `${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())} IST`
    );
  }

  function slotToTimePair(slotIdx) {
    const ms = FEED_START_MS + slotIdx * SLOT_MS;
    return {
      utc: formatUtcFromMs(ms),
      ist: formatIstFromMs(ms),
    };
  }

  function slotTimeOfDayLabel(slotInDay) {
    const utcMs = Date.UTC(2026, 11, 8, 0, 0, 0) + slotInDay * SLOT_MS;
    const istMs = utcMs + IST_OFFSET_MS;
    const u = new Date(utcMs);
    const i = new Date(istMs);
    return {
      utc: `${pad2(u.getUTCHours())}:${pad2(u.getUTCMinutes())} UTC`,
      ist: `${pad2(i.getUTCHours())}:${pad2(i.getUTCMinutes())} IST`,
    };
  }

  function formatDuration(minutes) {
    const h = Math.floor(minutes / 60);
    const m = minutes % 60;
    if (h === 0) return `${m}m`;
    if (m === 0) return `${h}h`;
    return `${h}h ${m}m`;
  }

  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function escapeHtml(str) {
    return String(str)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  // Theme management
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem("noc_theme", theme);
    const isDark = theme === "dark";
    $("theme-toggle").setAttribute("aria-pressed", String(isDark));
    $("theme-icon").textContent = isDark ? "☀" : "☾";
    $("theme-label").textContent = isDark ? "Light mode" : "Dark mode";
    if (state.timeline) {
      drawTimelineAxis();
      drawTimelineCanvas();
    }
    if (state.drawerContext && state.drawerContext.cellData) {
      drawDetailChart();
    }
  }

  function initTheme() {
    const saved = localStorage.getItem("noc_theme");
    const initial = saved === "light" || saved === "dark" ? saved : "dark";
    applyTheme(initial);
    $("theme-toggle").addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme");
      applyTheme(cur === "dark" ? "light" : "dark");
    });
  }

  async function fetchJson(url) {
    const res = await fetch(url);
    if (!res.ok) {
      throw new Error(`HTTP ${res.status} on ${url}`);
    }
    return res.json();
  }

  async function loadAll() {
    $("loading-state").classList.remove("hidden");
    $("error-state").classList.add("hidden");
    try {
      const [overview, timeline, incidentsResp] = await Promise.all([
        fetchJson("/api/overview"),
        fetchJson("/api/timeline"),
        fetchJson("/api/incidents"),
      ]);
      state.overview = overview;
      state.timeline = timeline;
      state.incidents = incidentsResp.incidents || [];
      state.maintenance = overview.maintenance_windows || [];

      renderHeaderAndKpis();
      renderNeedsAttention();
      applyTimelineFilter();
      renderIncidentsTable();
      renderMaintenanceTable();
    } catch (err) {
      $("error-message").textContent = `Unable to load console data (${err.message}).`;
      $("error-state").classList.remove("hidden");
    } finally {
      $("loading-state").classList.add("hidden");
    }
  }

  function renderHeaderAndKpis() {
    const ov = state.overview;
    const h = ov.headline;
    $("handover-ref-badge").textContent = ov.handover_ref;
    $("summary-sentence").textContent = ov.summary_sentence;
    $("kpi-unplanned").textContent = String(h.unplanned_incidents);
    $("kpi-planned-sub").textContent = `${h.planned_incidents} planned maintenance excluded`;
    $("kpi-sleeping").textContent = String(h.sleeping_suspects);
    $("kpi-traffic").textContent = `${Number(h.total_traffic_gb).toLocaleString("en-US", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })} GB`;
    const readingsCount = ov.diagnostics?.clean_readings ?? ov.answers.A1;
    $("kpi-readings-sub").textContent = `${readingsCount.toLocaleString("en-US")} clean readings (R1/R3)`;
    $("kpi-prb").textContent = `${Number(h.mean_prb_pct).toFixed(2)}%`;
  }

  function renderNeedsAttention() {
    const items = state.overview ? state.overview.needs_attention : [];
    const listEl = $("attention-list");
    const emptyEl = $("attention-empty");
    const countEl = $("attention-count");
    const toggleBtn = $("attention-toggle-btn");

    countEl.textContent = `${items.length} items`;
    if (!items.length) {
      listEl.innerHTML = "";
      emptyEl.classList.remove("hidden");
      toggleBtn.classList.add("hidden");
      return;
    }
    emptyEl.classList.add("hidden");

    const limit = 12;
    const visible = state.attentionShowAll ? items : items.slice(0, limit);
    if (items.length <= limit) {
      toggleBtn.classList.add("hidden");
    } else {
      toggleBtn.classList.remove("hidden");
      toggleBtn.textContent = state.attentionShowAll
        ? "Show top 12"
        : `Show all (${items.length})`;
    }

    listEl.innerHTML = visible
      .map((item, idx) => {
        const isSleep = item.kind === "sleeping";
        const badgeCls = isSleep ? "badge-sleeping" : "badge-unplanned";
        const badgeLabel = isSleep ? "◆ Sleeping suspect" : "▲ Unplanned outage";
        const cardCls = isSleep ? "is-sleeping" : "is-unplanned";
        const cellsText = item.cells.join(", ");
        const durText = `${formatDuration(item.duration_min)} (${item.duration_slots} slots)`;
        return `
          <button type="button" class="attention-card ${cardCls}" data-att-idx="${idx}">
            <div class="att-top">
              <span class="badge ${badgeCls}">${badgeLabel}</span>
              <span class="att-site">${escapeHtml(item.site_id)} · ${escapeHtml(item.vendor)} (${escapeHtml(item.cluster)})</span>
            </div>
            <div class="att-cells">Cells: ${escapeHtml(cellsText)}</div>
            <div class="att-times">
              Start: ${escapeHtml(item.start_utc)} / ${escapeHtml(item.start_ist)} · Duration: ${escapeHtml(durText)}
            </div>
            <div class="att-reason">${escapeHtml(item.reason)}</div>
          </button>
        `;
      })
      .join("");

    listEl.querySelectorAll(".attention-card").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = visible[Number(btn.dataset.attIdx)];
        openDetailDrawer(item.cells[0], item.cells, item, btn);
      });
    });
  }

  // Timeline Map
  function applyTimelineFilter() {
    if (!state.timeline) return;
    const query = $("timeline-search").value.trim().toLowerCase();
    const problemOnly = $("problem-only-toggle").checked;
    const allRows = state.timeline.rows;

    const filtered = allRows.filter((row) => {
      if (problemOnly && !row.is_problem) return false;
      if (!query) return true;
      return (
        row.cell_id.toLowerCase().includes(query) ||
        row.site_id.toLowerCase().includes(query) ||
        row.cluster.toLowerCase().includes(query) ||
        row.vendor.toLowerCase().includes(query)
      );
    });

    state.filteredTimelineRows = filtered;
    $("timeline-count").textContent = `${filtered.length} / ${allRows.length} cells`;

    const emptyEl = $("timeline-empty");
    const viewportEl = $("timeline-viewport");
    if (filtered.length === 0) {
      emptyEl.classList.remove("hidden");
      viewportEl.classList.add("hidden");
      return;
    }
    emptyEl.classList.add("hidden");
    viewportEl.classList.remove("hidden");

    renderTimelineLabels();
    drawTimelineAxis();
    drawTimelineCanvas();
  }

  function renderTimelineLabels() {
    const labelsEl = $("timeline-labels");
    const rows = state.filteredTimelineRows;
    let prevSite = null;
    labelsEl.innerHTML = rows
      .map((row, idx) => {
        const isSiteStart = prevSite !== null && row.site_id !== prevSite;
        prevSite = row.site_id;
        let glyph = '<span class="tl-glyph tl-glyph-ok" aria-hidden="true">●</span>';
        if (row.is_sleeping) {
          glyph = '<span class="tl-glyph tl-glyph-sleep" aria-hidden="true">◆</span>';
        } else if (row.has_unplanned || row.is_problem) {
          glyph = '<span class="tl-glyph tl-glyph-down" aria-hidden="true">▲</span>';
        } else if (row.is_decommissioned) {
          glyph = '<span class="tl-glyph tl-glyph-decomm" aria-hidden="true">×</span>';
        }
        return `
          <button type="button" class="tl-row-btn ${isSiteStart ? "site-start" : ""}" data-row-idx="${idx}" role="listitem" title="${escapeHtml(row.cell_id)} (${escapeHtml(row.vendor)}, ${row.band_mhz} MHz)">
            <span>${glyph}${escapeHtml(row.cell_id)}</span>
            <span class="tl-row-meta">${escapeHtml(row.vendor[0])}${row.band_mhz}</span>
          </button>
        `;
      })
      .join("");

    labelsEl.querySelectorAll(".tl-row-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const row = rows[Number(btn.dataset.rowIdx)];
        openDetailForTimelineRow(row, btn);
      });
    });
  }

  function drawTimelineAxis() {
    const canvas = $("timeline-axis");
    const width = TOTAL_SLOTS * SLOT_W;
    const height = 44;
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
    ctx.textBaseline = "top";

    // Tick every 6 hours (72 slots)
    for (let s = 0; s <= TOTAL_SLOTS; s += 72) {
      const x = Math.min(width - 1, s * SLOT_W);
      ctx.strokeStyle = s === DAY2_SLOT ? strongColor : gridColor;
      ctx.lineWidth = s === DAY2_SLOT ? 2 : 1;
      ctx.beginPath();
      ctx.moveTo(x + 0.5, 0);
      ctx.lineTo(x + 0.5, height);
      ctx.stroke();

      if (s < TOTAL_SLOTS) {
        const tp = slotToTimePair(s);
        const utcShort = tp.utc.slice(5, 16) + "Z";
        const istShort = tp.ist.slice(5, 16) + " IST";
        ctx.fillStyle = s === DAY2_SLOT ? strongColor : textColor;
        ctx.fillText(s === DAY2_SLOT ? `DAY 2 · ${utcShort}` : utcShort, x + 4, 5);
        ctx.fillStyle = textColor;
        ctx.fillText(istShort, x + 4, 21);
      }
    }
  }

  function drawTimelineCanvas() {
    const canvas = $("timeline-canvas");
    const rows = state.filteredTimelineRows;
    const width = TOTAL_SLOTS * SLOT_W;
    const height = rows.length * ROW_H;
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
    for (let r = 0; r < rows.length; r++) {
      const row = rows[r];
      const y = r * ROW_H;
      const states = row.states;

      // Batch contiguous slots of identical state for crisp fast drawing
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

      // Tan maintenance window shading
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

      // Site group divider line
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

    // 6-hour vertical grid lines + Day 2 divider at slot 288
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
  }

  function findRowProblem(row) {
    if (!state.overview) return null;
    const sus = (state.overview.needs_attention || []).find(
      (item) => item.kind === "sleeping" && item.cell_id === row.cell_id
    );
    if (sus) return sus;
    const inc = state.incidents.find((item) => item.cells.includes(row.cell_id));
    return inc || null;
  }

  function openDetailForTimelineRow(row, triggerEl) {
    const prob = findRowProblem(row);
    const cells = prob ? prob.cells : [row.cell_id];
    openDetailDrawer(row.cell_id, cells, prob, triggerEl);
  }

  function setupTimelineInteractions() {
    const canvas = $("timeline-canvas");
    const tooltip = $("hover-tooltip");

    canvas.addEventListener("mousemove", (e) => {
      const rows = state.filteredTimelineRows;
      if (!rows.length) return;
      const rect = canvas.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;
      const slotIdx = Math.max(0, Math.min(TOTAL_SLOTS - 1, Math.floor(x / SLOT_W)));
      const rowIdx = Math.max(0, Math.min(rows.length - 1, Math.floor(y / ROW_H)));
      const row = rows[rowIdx];
      const st = row.states[slotIdx];
      const tp = slotToTimePair(slotIdx);
      const maintMatch = (row.maint || []).find(([a, b]) => slotIdx >= a && slotIdx < b);

      tooltip.innerHTML = `
        <div class="tooltip-title">${escapeHtml(row.cell_id)} (${escapeHtml(row.site_id)})</div>
        <div class="tooltip-row">${escapeHtml(row.cluster)} · ${escapeHtml(row.vendor)} · ${row.band_mhz} MHz</div>
        <div class="tooltip-row">Slot ${slotIdx} (${slotIdx >= DAY2_SLOT ? "Day 2" : "Day 1"})</div>
        <div class="tooltip-row">${escapeHtml(tp.utc)}</div>
        <div class="tooltip-row">${escapeHtml(tp.ist)}</div>
        <div class="tooltip-row">Status: <strong>${escapeHtml(STATE_LABELS[st] || "Unknown")}</strong></div>
        ${maintMatch ? `<div class="tooltip-row">Maint window: ${escapeHtml(maintMatch[2])}</div>` : ""}
      `;
      tooltip.classList.remove("hidden");
      const left = Math.min(window.innerWidth - 310, e.clientX + 14);
      const top = Math.min(window.innerHeight - 140, e.clientY + 14);
      tooltip.style.left = `${Math.max(8, left)}px`;
      tooltip.style.top = `${Math.max(8, top)}px`;
    });

    canvas.addEventListener("mouseleave", () => {
      tooltip.classList.add("hidden");
    });

    canvas.addEventListener("click", (e) => {
      const rows = state.filteredTimelineRows;
      if (!rows.length) return;
      const rect = canvas.getBoundingClientRect();
      const y = e.clientY - rect.top;
      const rowIdx = Math.max(0, Math.min(rows.length - 1, Math.floor(y / ROW_H)));
      openDetailForTimelineRow(rows[rowIdx], canvas);
    });
  }

  // Incidents & Maintenance Tables
  function renderIncidentsTable() {
    const all = state.incidents || [];
    const plannedCount = all.filter((x) => x.planned).length;
    const unplannedCount = all.length - plannedCount;
    $("filter-all").textContent = `All (${all.length})`;
    $("filter-unplanned").textContent = `Unplanned (${unplannedCount})`;
    $("filter-planned").textContent = `Planned (${plannedCount})`;

    let rows = all.filter((inc) => {
      if (state.incidentFilter === "planned") return inc.planned;
      if (state.incidentFilter === "unplanned") return !inc.planned;
      return true;
    });

    const { key, dir } = state.incidentSort;
    const mul = dir === "asc" ? 1 : -1;
    rows = [...rows].sort((a, b) => {
      let va = a[key];
      let vb = b[key];
      if (key === "planned") {
        va = a.planned ? 1 : 0;
        vb = b.planned ? 1 : 0;
      } else if (key === "ticket") {
        va = a.ticket || "zzz";
        vb = b.ticket || "zzz";
      }
      if (typeof va === "number" && typeof vb === "number") {
        return (va - vb) * mul;
      }
      return String(va).localeCompare(String(vb)) * mul;
    });

    // Update sort indicators
    document.querySelectorAll("#incidents-table .sort-btn").forEach((btn) => {
      const ind = btn.querySelector(".sort-ind");
      if (btn.dataset.sort === key) {
        ind.textContent = dir === "asc" ? "↑" : "↓";
        btn.closest("th").setAttribute("aria-sort", dir === "asc" ? "ascending" : "descending");
      } else {
        ind.textContent = "";
        btn.closest("th").removeAttribute("aria-sort");
      }
    });

    const tbody = $("incidents-tbody");
    const emptyEl = $("incidents-empty");
    if (!rows.length) {
      tbody.innerHTML = "";
      emptyEl.classList.remove("hidden");
      return;
    }
    emptyEl.classList.add("hidden");

    tbody.innerHTML = rows
      .map((inc, idx) => {
        const badge = inc.planned
          ? '<span class="badge badge-planned">▒ Planned</span>'
          : '<span class="badge badge-unplanned">▲ Unplanned</span>';
        const ticketText = inc.ticket
          ? `<span class="mono">${escapeHtml(inc.ticket)}</span><span class="sub-time">${escapeHtml(inc.activity || "")}</span>`
          : '<span class="sub-time">—</span>';
        return `
          <tr class="clickable-row" tabindex="0" data-inc-idx="${idx}">
            <td>${badge}</td>
            <td class="mono"><strong>${escapeHtml(inc.site_id)}</strong><span class="sub-time">${escapeHtml(inc.cluster)} · ${escapeHtml(inc.vendor)}</span></td>
            <td class="mono">${escapeHtml(inc.cells.join(", "))}</td>
            <td class="mono">${escapeHtml(inc.start_utc)}<span class="sub-time">${escapeHtml(inc.start_ist)}</span></td>
            <td class="mono">${escapeHtml(formatDuration(inc.duration_min))}<span class="sub-time">${inc.duration_slots} slots</span></td>
            <td>${ticketText}</td>
            <td>${escapeHtml(inc.reason)}</td>
          </tr>
        `;
      })
      .join("");

    tbody.querySelectorAll("tr.clickable-row").forEach((tr) => {
      const activate = () => {
        const inc = rows[Number(tr.dataset.incIdx)];
        openDetailDrawer(inc.cells[0], inc.cells, inc, tr);
      };
      tr.addEventListener("click", activate);
      tr.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          activate();
        }
      });
    });
  }

  function renderMaintenanceTable() {
    const tbody = $("maint-tbody");
    tbody.innerHTML = (state.maintenance || [])
      .map((w) => {
        const statusBadge = w.matched_incident
          ? '<span class="badge badge-planned">▒ Outage matched</span>'
          : '<span class="badge badge-neutral">○ No outage observed</span>';
        return `
          <tr>
            <td class="mono"><strong>${escapeHtml(w.ticket)}</strong></td>
            <td class="mono">${escapeHtml(w.site_id)}</td>
            <td>${escapeHtml(w.activity)}</td>
            <td class="mono">${escapeHtml(w.start_utc)} → ${escapeHtml(w.end_utc)}</td>
            <td class="mono">${escapeHtml(w.start_ist)} → ${escapeHtml(w.end_ist)}</td>
            <td>${statusBadge}</td>
          </tr>
        `;
      })
      .join("");
  }

  // Detail Drawer & Day 1 vs Day 2 Overlay Chart
  async function openDetailDrawer(cellId, candidateCells, problemObj, triggerEl) {
    state.lastFocusedEl = triggerEl || document.activeElement;
    state.drawerContext = {
      cellId,
      cells: candidateCells && candidateCells.length ? candidateCells : [cellId],
      activeProblem: problemObj || null,
      cellData: null,
    };

    $("detail-backdrop").classList.remove("hidden");
    $("detail-drawer").classList.remove("hidden");
    $("drawer-close").focus();

    renderDrawerTabs();
    await loadCellDetail(cellId);
  }

  function closeDetailDrawer() {
    $("detail-backdrop").classList.add("hidden");
    $("detail-drawer").classList.add("hidden");
    $("hover-tooltip").classList.add("hidden");
    if (state.lastFocusedEl && typeof state.lastFocusedEl.focus === "function") {
      state.lastFocusedEl.focus();
    }
    state.drawerContext = null;
  }

  function renderDrawerTabs() {
    const ctx = state.drawerContext;
    const tabsEl = $("drawer-cell-tabs");
    if (!ctx || ctx.cells.length <= 1) {
      tabsEl.classList.add("hidden");
      tabsEl.innerHTML = "";
      return;
    }
    tabsEl.classList.remove("hidden");
    tabsEl.innerHTML = ctx.cells
      .map(
        (cid) => `
          <button type="button" role="tab" class="tab-btn ${cid === ctx.cellId ? "active" : ""}" aria-selected="${cid === ctx.cellId}" data-cid="${escapeHtml(cid)}">
            ${escapeHtml(cid)}
          </button>
        `
      )
      .join("");

    tabsEl.querySelectorAll("button").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextCid = btn.dataset.cid;
        ctx.cellId = nextCid;
        renderDrawerTabs();
        loadCellDetail(nextCid);
      });
    });
  }

  async function loadCellDetail(cellId) {
    $("drawer-title").textContent = cellId;
    $("drawer-loading").classList.remove("hidden");
    $("drawer-error").classList.add("hidden");
    try {
      const data = await fetchJson(`/api/cell/${encodeURIComponent(cellId)}`);
      if (!state.drawerContext || state.drawerContext.cellId !== cellId) return;
      state.drawerContext.cellData = data;
      renderDrawerContent();
    } catch (err) {
      $("drawer-error").textContent = `Failed to load telemetry for ${cellId}: ${err.message}`;
      $("drawer-error").classList.remove("hidden");
    } finally {
      $("drawer-loading").classList.add("hidden");
    }
  }

  function renderDrawerContent() {
    const ctx = state.drawerContext;
    const data = ctx.cellData;
    const cell = data.cell;
    const prob = ctx.activeProblem || data.sleeping[0] || data.incidents[0] || null;
    ctx.activeProblem = prob;

    const badges = [];
    if (cell.is_sleeping) badges.push('<span class="badge badge-sleeping">◆ Sleeping suspect</span>');
    if (cell.has_unplanned) badges.push('<span class="badge badge-unplanned">▲ Unplanned outage</span>');
    if (cell.is_decommissioned) badges.push('<span class="badge badge-neutral">× Decommissioned</span>');
    if (!badges.length) badges.push('<span class="badge badge-ok">● Normal</span>');
    $("drawer-badges").innerHTML = badges.join(" ");

    $("drawer-title").textContent = `${cell.cell_id} — ${cell.site_id}`;
    $("drawer-meta").textContent =
      `Cluster ${cell.cluster} · Vendor ${cell.vendor} · ${cell.band_mhz} MHz · Status: ${cell.status}` +
      (cell.decommissioned_at ? ` (decommissioned ${cell.decommissioned_at})` : "");

    const pBox = $("drawer-problem-box");
    if (prob) {
      const kindTitle =
        prob.kind === "sleeping"
          ? "◆ Sleeping Cell Suspect"
          : prob.planned
          ? `▒ Planned Maintenance (${prob.ticket})`
          : "▲ Unplanned Outage";
      pBox.innerHTML = `
        <strong>${escapeHtml(kindTitle)} · ${escapeHtml(formatDuration(prob.duration_min))} (${prob.duration_slots} slots)</strong>
        <div class="mono" style="font-size:0.78rem;margin-bottom:4px;">
          ${escapeHtml(prob.start_utc)} → ${escapeHtml(prob.end_utc)}<br>
          ${escapeHtml(prob.start_ist)} → ${escapeHtml(prob.end_ist)}
        </div>
        <div>${escapeHtml(prob.reason)}</div>
      `;
      pBox.classList.remove("hidden");
    } else {
      pBox.classList.add("hidden");
    }

    const downCount = (data.series.avail_sec || []).filter((v) => v === 0).length;
    const missingCount = (data.series.avail_sec || []).filter((v) => v === null).length;
    $("drawer-stats").innerHTML = `
      <div class="stat-mini">
        <div class="stat-mini-label">48h Traffic</div>
        <div class="stat-mini-val">${cell.traffic_gb.toFixed(2)} GB</div>
      </div>
      <div class="stat-mini">
        <div class="stat-mini-label">Mean PRB</div>
        <div class="stat-mini-val">${cell.mean_prb.toFixed(2)}%</div>
      </div>
      <div class="stat-mini">
        <div class="stat-mini-label">Down Slots</div>
        <div class="stat-mini-val">${downCount} (${downCount * 5}m)</div>
      </div>
      <div class="stat-mini">
        <div class="stat-mini-label">Missing Slots</div>
        <div class="stat-mini-val">${missingCount}</div>
      </div>
    `;

    const evs = [];
    for (const s of data.sleeping) {
      evs.push(
        `<div class="detail-event-item"><strong>Sleeping:</strong> ${escapeHtml(s.start_utc)} (${escapeHtml(s.start_ist)}) · ${formatDuration(s.duration_min)} — ${escapeHtml(s.reason)}</div>`
      );
    }
    for (const inc of data.incidents) {
      evs.push(
        `<div class="detail-event-item"><strong>${inc.planned ? "Planned" : "Unplanned"} Incident (${escapeHtml(inc.id)}):</strong> ${escapeHtml(inc.start_utc)} (${escapeHtml(inc.start_ist)}) · ${formatDuration(inc.duration_min)} — ${escapeHtml(inc.reason)}</div>`
      );
    }
    for (const w of data.maintenance_windows) {
      evs.push(
        `<div class="detail-event-item"><strong>Approved Maintenance (${escapeHtml(w.ticket)}):</strong> ${escapeHtml(w.activity)} · ${escapeHtml(w.start_utc)} / ${escapeHtml(w.start_ist)} (${w.matched_incident ? "outage matched" : "no outage observed"})</div>`
      );
    }
    $("drawer-events").innerHTML = evs.join("");

    drawDetailChart();
  }

  function getShadedRangesInDay(prob) {
    if (!prob) return [];
    const a = prob.start_slot;
    const b = prob.end_slot;
    const ranges = [];
    // Intersect with Day 1 [0..287] and Day 2 [288..575] mapped onto 0..287
    if (a < DAY2_SLOT) {
      ranges.push([Math.max(0, a), Math.min(DAY2_SLOT - 1, b), "Day 1"]);
    }
    if (b >= DAY2_SLOT) {
      ranges.push([Math.max(0, a - DAY2_SLOT), Math.min(DAY2_SLOT - 1, b - DAY2_SLOT), "Day 2"]);
    }
    return ranges;
  }

  function drawDetailChart() {
    const ctxObj = state.drawerContext;
    if (!ctxObj || !ctxObj.cellData) return;
    const data = ctxObj.cellData;
    const d1 = data.day1_traffic_mb;
    const d2 = data.day2_traffic_mb;
    const prob = ctxObj.activeProblem;

    const canvas = $("detail-chart");
    const width = 680;
    const height = 280;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = width * dpr;
    canvas.height = height * dpr;
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    const pad = { top: 18, right: 16, bottom: 44, left: 56 };
    const plotW = width - pad.left - pad.right;
    const plotH = height - pad.top - pad.bottom;

    let maxVal = 10;
    for (let i = 0; i < DAY2_SLOT; i++) {
      if (d1[i] !== null && d1[i] > maxVal) maxVal = d1[i];
      if (d2[i] !== null && d2[i] > maxVal) maxVal = d2[i];
    }
    const yMax = Math.ceil((maxVal * 1.1) / 50) * 50 || 50;

    const xFor = (i) => pad.left + (i / (DAY2_SLOT - 1)) * plotW;
    const yFor = (v) => pad.top + plotH - (v / yMax) * plotH;

    // Problem period shading
    const shaded = getShadedRangesInDay(prob);
    const isSleep = prob && prob.kind === "sleeping";
    const shadeFill = isSleep ? cssVar("--purple-bg") : cssVar("--danger-bg");
    const shadeBorder = isSleep ? cssVar("--purple") : cssVar("--danger");

    for (const [s0, s1] of shaded) {
      const sx0 = xFor(s0);
      const sx1 = Math.max(sx0 + 3, xFor(s1));
      ctx.fillStyle = shadeFill;
      ctx.fillRect(sx0, pad.top, sx1 - sx0, plotH);
      ctx.strokeStyle = shadeBorder;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(sx0, pad.top);
      ctx.lineTo(sx0, pad.top + plotH);
      ctx.moveTo(sx1, pad.top);
      ctx.lineTo(sx1, pad.top + plotH);
      ctx.stroke();
    }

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

    // X ticks every 4 hours (48 slots)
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

    // Line plotter helper (breaks on missing nulls)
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

    ctxObj.chartGeom = { pad, plotW, plotH, width, height };
  }

  function setupDetailChartHover() {
    const canvas = $("detail-chart");
    const tooltip = $("hover-tooltip");

    canvas.addEventListener("mousemove", (e) => {
      const ctxObj = state.drawerContext;
      if (!ctxObj || !ctxObj.cellData || !ctxObj.chartGeom) return;
      const rect = canvas.getBoundingClientRect();
      const scaleX = ctxObj.chartGeom.width / rect.width;
      const x = (e.clientX - rect.left) * scaleX;
      const { pad, plotW } = ctxObj.chartGeom;
      if (x < pad.left || x > pad.left + plotW) {
        tooltip.classList.add("hidden");
        return;
      }
      const idx = Math.max(
        0,
        Math.min(DAY2_SLOT - 1, Math.round(((x - pad.left) / plotW) * (DAY2_SLOT - 1)))
      );
      const data = ctxObj.cellData;
      const v1 = data.day1_traffic_mb[idx];
      const v2 = data.day2_traffic_mb[idx];
      const s2 = idx + DAY2_SLOT;
      const prb2 = data.series.prb[s2];
      const rrc2 = data.series.rrc_conn[s2];
      const lbl = slotTimeOfDayLabel(idx);

      tooltip.innerHTML = `
        <div class="tooltip-title">${escapeHtml(lbl.utc)} / ${escapeHtml(lbl.ist)}</div>
        <div class="tooltip-row">Day 1 traffic: ${v1 !== null ? v1.toFixed(1) + " MB" : "missing"}</div>
        <div class="tooltip-row">Day 2 traffic: ${v2 !== null ? v2.toFixed(1) + " MB" : "missing"}</div>
        <div class="tooltip-row">Day 2 PRB: ${prb2 !== null ? prb2.toFixed(1) + "%" : "—"} · RRC: ${rrc2 !== null ? rrc2 : "—"}</div>
      `;
      tooltip.classList.remove("hidden");
      const left = Math.min(window.innerWidth - 290, e.clientX + 14);
      const top = Math.min(window.innerHeight - 110, e.clientY + 14);
      tooltip.style.left = `${Math.max(8, left)}px`;
      tooltip.style.top = `${Math.max(8, top)}px`;
    });

    canvas.addEventListener("mouseleave", () => {
      tooltip.classList.add("hidden");
    });
  }

  function bindEvents() {
    $("refresh-btn").addEventListener("click", loadAll);
    $("retry-btn").addEventListener("click", loadAll);

    $("attention-toggle-btn").addEventListener("click", () => {
      state.attentionShowAll = !state.attentionShowAll;
      renderNeedsAttention();
    });

    $("timeline-search").addEventListener("input", applyTimelineFilter);
    $("problem-only-toggle").addEventListener("change", applyTimelineFilter);
    $("clear-timeline-filter").addEventListener("click", () => {
      $("timeline-search").value = "";
      $("problem-only-toggle").checked = false;
      applyTimelineFilter();
    });

    document.querySelectorAll(".filter-tabs .tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".filter-tabs .tab-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.incidentFilter = btn.dataset.filter;
        renderIncidentsTable();
      });
    });

    document.querySelectorAll("#incidents-table .sort-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.dataset.sort;
        if (state.incidentSort.key === key) {
          state.incidentSort.dir = state.incidentSort.dir === "asc" ? "desc" : "asc";
        } else {
          state.incidentSort.key = key;
          state.incidentSort.dir = key === "site_id" || key === "ticket" ? "asc" : "desc";
        }
        renderIncidentsTable();
      });
    });

    $("drawer-close").addEventListener("click", closeDetailDrawer);
    $("detail-backdrop").addEventListener("click", closeDetailDrawer);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && state.drawerContext) {
        closeDetailDrawer();
      }
    });

    setupTimelineInteractions();
    setupDetailChartHover();
  }

  document.addEventListener("DOMContentLoaded", () => {
    initTheme();
    bindEvents();
    loadAll();
  });
})();
