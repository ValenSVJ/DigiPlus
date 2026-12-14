export const FEED_START_MS = Date.UTC(2026, 11, 7, 0, 0, 0); // 2026-12-07T00:00:00Z
export const SLOT_MS = 300_000;
export const IST_OFFSET_MS = 5.5 * 3600_000;
export const TOTAL_SLOTS = 576;
export const DAY2_SLOT = 288;

export const STATE_LABELS = {
  0: "Missing data",
  1: "Up",
  2: "Down",
  3: "Sleeping suspect",
  4: "Decommissioned",
};

function pad2(n) {
  return String(n).padStart(2, "0");
}

export function formatUtcFromMs(ms) {
  const d = new Date(ms);
  return (
    `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())} ` +
    `${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())} UTC`
  );
}

export function formatIstFromMs(ms) {
  const d = new Date(ms + IST_OFFSET_MS);
  return (
    `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())} ` +
    `${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())} IST`
  );
}

export function formatSlotTime(slotIdx, tz = "UTC") {
  const ms = FEED_START_MS + slotIdx * SLOT_MS;
  return tz === "IST" ? formatIstFromMs(ms) : formatUtcFromMs(ms);
}

export function formatSlotShort(slotIdx, tz = "UTC") {
  const full = formatSlotTime(slotIdx, tz);
  // "2026-12-08 05:30 IST" -> "Dec 8, 05:30 IST"
  const monthDay = full.slice(5, 10);
  const day = Number(monthDay.slice(3, 5));
  const timePart = full.slice(11);
  return `Dec ${day}, ${timePart}`;
}

export function formatSlotClockOnly(slotIdx, tz = "UTC") {
  const full = formatSlotTime(slotIdx, tz);
  // "2026-12-08 05:30 IST" -> "05:30"
  return full.slice(11, 16);
}

export function formatSlotDateLabel(slotIdx, tz = "UTC") {
  const full = formatSlotTime(slotIdx, tz);
  const day = Number(full.slice(8, 10));
  return `Dec ${day}`;
}

export function getFeedDateSpans(tz = "UTC") {
  const spans = [];
  let curLabel = formatSlotDateLabel(0, tz);
  let startSlot = 0;
  for (let s = 1; s < TOTAL_SLOTS; s++) {
    const lbl = formatSlotDateLabel(s, tz);
    if (lbl !== curLabel) {
      spans.push({ startSlot, endSlot: s, label: curLabel });
      curLabel = lbl;
      startSlot = s;
    }
  }
  spans.push({ startSlot, endSlot: TOTAL_SLOTS, label: curLabel });
  return spans;
}

export function pickTzTime(utcStr, istStr, tz = "UTC") {
  return tz === "IST" ? istStr : utcStr;
}

export function slotTimeOfDay(slotInDay, tz = "UTC") {
  const utcMs = Date.UTC(2026, 11, 8, 0, 0, 0) + slotInDay * SLOT_MS;
  const ms = tz === "IST" ? utcMs + IST_OFFSET_MS : utcMs;
  const d = new Date(ms);
  return `${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())} ${tz}`;
}

export function formatDuration(minutes) {
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  if (h === 0) return `${m}m`;
  if (m === 0) return `${h}h`;
  return `${h}h ${m}m`;
}

export function humanizeReason(reason) {
  if (!reason) return "";
  return reason
    .replaceAll("(avail_sec = 0)", "(zero availability)")
    .replaceAll("(avail_sec>0)", "(cell available)")
    .replaceAll("/slot", " per 5m")
    .replaceAll("RRC", "connections");
}

export function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}
