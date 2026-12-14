export const FEED_START_MS = Date.UTC(2026, 11, 7, 0, 0, 0); // 2026-12-07T00:00:00Z
export const SLOT_MS = 300_000;
export const IST_OFFSET_MS = 5.5 * 3600_000;
export const TOTAL_SLOTS = 576;
export const DAY2_SLOT = 288;

export const STATE_LABELS = {
  0: "Missing row",
  1: "Up",
  2: "Down (avail_sec = 0)",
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

export function slotToTimePair(slotIdx) {
  const ms = FEED_START_MS + slotIdx * SLOT_MS;
  return {
    utc: formatUtcFromMs(ms),
    ist: formatIstFromMs(ms),
  };
}

export function slotTimeOfDayLabel(slotInDay) {
  const utcMs = Date.UTC(2026, 11, 8, 0, 0, 0) + slotInDay * SLOT_MS;
  const istMs = utcMs + IST_OFFSET_MS;
  const u = new Date(utcMs);
  const i = new Date(istMs);
  return {
    utc: `${pad2(u.getUTCHours())}:${pad2(u.getUTCMinutes())} UTC`,
    ist: `${pad2(i.getUTCHours())}:${pad2(i.getUTCMinutes())} IST`,
  };
}

export function formatDuration(minutes) {
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  if (h === 0) return `${m}m`;
  if (m === 0) return `${h}h`;
  return `${h}h ${m}m`;
}

export function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}
