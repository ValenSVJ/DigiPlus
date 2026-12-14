"""Domain rules for the Night Shift Handover pipeline.

Each rule (R1-R7 plus sleeping-cell detection) is isolated in its own small
function so individual rules can be inspected, tested, and updated cleanly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

SLOT_SECONDS = 300
TOTAL_SLOTS = 576
DAY2_START_SLOT = 288
MAX_LATENESS_SLOTS = 24  # 2 hours = 24 x 5-min slots
BYTES_PER_GB = 1_000_000_000

# Sleeping-cell thresholds (Day 2 vs Day 1 same time of day)
MIN_SLEEPING_SLOTS = 12  # 1 hour = 12 consecutive 5-min slots
MIN_DAY1_MEDIAN_BYTES = 20_000_000  # 20 MB/slot normal baseline
MAX_DAY2_MEAN_BYTES = 5_000_000     # <= 5 MB/slot while asleep
MAX_DAY2_TO_DAY1_RATIO = 0.05       # < 5% of Day 1 median traffic


@dataclass(frozen=True)
class SlotReading:
    """Single KPI reading for one cell and one 5-minute slot."""

    slot_idx: int
    ingest_seq: int
    dl_bytes_total: int
    prb_raw: Optional[float]
    rrc_conn: int
    drop_calls: int
    call_attempts: int
    avail_sec: int


def rule_r1_deduplicate(
    existing: Optional[SlotReading], candidate: SlotReading
) -> Tuple[SlotReading, bool]:
    """R1: One reading per cell per slot; the highest ingest_seq wins.

    Returns (winning_reading, replaced_or_dropped_duplicate).
    """
    if existing is None:
        return candidate, False
    if candidate.ingest_seq > existing.ingest_seq:
        return candidate, True
    return existing, True


def rule_r2_is_slot_finalisable(
    slot_idx: int,
    watermark_slot: int,
    max_lateness_slots: int = MAX_LATENESS_SLOTS,
) -> bool:
    """R2: Rows arrive at most 2 hours (24 slots) late.

    A slot is safe to finalise once the stream watermark is strictly more than
    max_lateness_slots ahead of it.
    """
    return slot_idx < watermark_slot - max_lateness_slots


def rule_r3_traffic_bytes(
    prev_dl_bytes: Optional[int], curr_dl_bytes: int
) -> Tuple[int, bool]:
    """R3: Traffic delta from running counter dl_bytes_total.

    - First reading for a cell counts as 0 traffic.
    - If curr >= prev, traffic = curr - prev.
    - If curr < prev, the cell restarted: traffic = curr.
    Returns (traffic_bytes, counter_restarted).
    """
    if prev_dl_bytes is None:
        return 0, False
    if curr_dl_bytes >= prev_dl_bytes:
        return curr_dl_bytes - prev_dl_bytes, False
    return curr_dl_bytes, True


def rule_r4_is_cell_down(avail_sec: int) -> bool:
    """R4: A cell is down only when avail_sec == 0. Missing rows are not down."""
    return avail_sec == 0


MIN_CONSECUTIVE_DOWN_SLOTS = 3


def rule_r5_cell_down_runs(
    down_slots: Sequence[int],
    min_consecutive: int = MIN_CONSECUTIVE_DOWN_SLOTS,
) -> List[Tuple[int, int]]:
    """R5 (part 1): Group consecutive down slots for one cell into incidents.

    An incident requires min_consecutive (default 3) or more consecutive down
    slots; shorter down runs are ignored. Returns inclusive (start_slot, end_slot).
    """
    if not down_slots:
        return []
    runs: List[Tuple[int, int]] = []
    start = down_slots[0]
    end = down_slots[0]
    for slot in down_slots[1:]:
        if slot == end + 1:
            end = slot
        else:
            if end - start + 1 >= min_consecutive:
                runs.append((start, end))
            start = slot
            end = slot
    if end - start + 1 >= min_consecutive:
        runs.append((start, end))
    return runs


def rule_r5_merge_site_incidents(
    cell_runs: Iterable[Tuple[str, str, int, int]]
) -> List[dict]:
    """R5 (part 2): Merge overlapping cell incidents on the same site.

    Input items: (site_id, cell_id, start_slot, end_slot) where slots are inclusive.
    Time intervals are [start_slot, end_slot + 1) so incidents on the same site
    that overlap in time count as one site incident.
    """
    by_site: Dict[str, List[Tuple[int, int, str]]] = {}
    for site_id, cell_id, start_slot, end_slot in cell_runs:
        by_site.setdefault(site_id, []).append((start_slot, end_slot + 1, cell_id))

    merged: List[dict] = []
    for site_id, intervals in sorted(by_site.items()):
        intervals.sort(key=lambda item: (item[0], item[1], item[2]))
        cur_start, cur_end_excl, first_cell = intervals[0]
        cur_cells = {first_cell}
        for s_excl_start, s_excl_end, cell_id in intervals[1:]:
            if s_excl_start < cur_end_excl:
                if s_excl_end > cur_end_excl:
                    cur_end_excl = s_excl_end
                cur_cells.add(cell_id)
            else:
                merged.append(
                    {
                        "site_id": site_id,
                        "start_slot": cur_start,
                        "end_slot": cur_end_excl - 1,
                        "cells": sorted(cur_cells),
                    }
                )
                cur_start, cur_end_excl = s_excl_start, s_excl_end
                cur_cells = {cell_id}
        merged.append(
            {
                "site_id": site_id,
                "start_slot": cur_start,
                "end_slot": cur_end_excl - 1,
                "cells": sorted(cur_cells),
            }
        )
    return merged


def rule_r6_classify_incident(
    inc_start_ts: int,
    inc_end_ts: int,
    site_windows: Sequence[dict],
) -> Tuple[bool, Optional[dict]]:
    """R6: Incident fully inside a maintenance window for its site is planned.

    All others are unplanned. Returns (is_planned, matched_window_or_None).
    """
    for win in site_windows:
        if inc_start_ts >= win["start_ts"] and inc_end_ts <= win["end_ts"]:
            return True, win
    return False, None


def rule_r7_detect_vendor_prb_scales(
    vendor_max_prb: Dict[str, float],
) -> Dict[str, float]:
    """R7: Detect PRB scale per vendor from observed data (0-1 ratio vs 0-100%).

    When a vendor's maximum observed non-empty PRB is <= 1.0, its readings are
    ratios and must be multiplied by 100.0 to convert to percentage.
    """
    scales: Dict[str, float] = {}
    for vendor, max_val in vendor_max_prb.items():
        scales[vendor] = 100.0 if 0.0 <= max_val <= 1.0 else 1.0
    return scales


def rule_r7_scale_prb(prb_raw: Optional[float], scale: float) -> Optional[float]:
    """R7: Convert one PRB reading to percentage (0-100), keeping empty as None."""
    if prb_raw is None:
        return None
    return prb_raw * scale


def is_after_decommission(slot_ts: int, decomm_ts: Optional[int]) -> bool:
    """Silence at or after decommissioned_at is expected, not a fault."""
    return decomm_ts is not None and slot_ts >= decomm_ts


def detect_cell_sleeping_runs(
    slot_traffic: Sequence[Optional[int]],
    slot_avail: Sequence[Optional[int]],
    slot_rrc: Sequence[Optional[int]],
    decomm_slot: Optional[int],
) -> List[dict]:
    """Detect Day 2 sleeping periods for a single cell.

    Criteria (strict to avoid false positives):
    - Only Day 2 slots (288..575) strictly before any decommission slot.
    - Missing rows are never treated as evidence (missing breaks a run).
    - Cell must be available (avail_sec > 0) and carry near-zero traffic
      (<= MAX_DAY2_MEAN_BYTES) for at least MIN_SLEEPING_SLOTS (12 slots = 1h).
    - Compare against the exact same slots on Day 1 (slot - 288) using only
      present, available Day 1 slots; require >= MIN_SLEEPING_SLOTS paired
      Day 1 slots with Day 1 median >= MIN_DAY1_MEDIAN_BYTES (so cells that are
      quiet at the same time every day are excluded) and Day 2 mean traffic
      < MAX_DAY2_TO_DAY1_RATIO * Day 1 median.
    """
    end_limit = TOTAL_SLOTS if decomm_slot is None else min(TOTAL_SLOTS, decomm_slot)
    candidate_runs: List[List[int]] = []
    cur: List[int] = []

    for s in range(DAY2_START_SLOT, end_limit):
        avail = slot_avail[s]
        traf = slot_traffic[s]
        if avail is not None and avail > 0 and traf is not None and traf <= MAX_DAY2_MEAN_BYTES:
            cur.append(s)
        else:
            if len(cur) >= MIN_SLEEPING_SLOTS:
                candidate_runs.append(cur)
            cur = []
    if len(cur) >= MIN_SLEEPING_SLOTS:
        candidate_runs.append(cur)

    suspects: List[dict] = []
    for run in candidate_runs:
        d1_vals: List[int] = []
        d2_vals: List[int] = []
        d2_rrc_vals: List[int] = []
        for s in run:
            d2_vals.append(slot_traffic[s] or 0)
            if slot_rrc[s] is not None:
                d2_rrc_vals.append(slot_rrc[s] or 0)
            d1_s = s - DAY2_START_SLOT
            if (
                slot_avail[d1_s] is not None
                and slot_avail[d1_s] > 0
                and slot_traffic[d1_s] is not None
            ):
                d1_vals.append(slot_traffic[d1_s] or 0)

        if len(d1_vals) < MIN_SLEEPING_SLOTS:
            continue

        d1_sorted = sorted(d1_vals)
        d1_median = d1_sorted[len(d1_sorted) // 2]
        d1_mean = sum(d1_vals) / len(d1_vals)
        d2_mean = sum(d2_vals) / len(d2_vals)
        d2_max = max(d2_vals)
        d2_rrc_max = max(d2_rrc_vals) if d2_rrc_vals else 0

        if d1_median < MIN_DAY1_MEDIAN_BYTES:
            continue
        if d2_mean >= MAX_DAY2_TO_DAY1_RATIO * d1_median:
            continue

        suspects.append(
            {
                "start_slot": run[0],
                "end_slot": run[-1],
                "duration_slots": len(run),
                "day1_paired_slots": len(d1_vals),
                "day1_median_bytes": d1_median,
                "day1_mean_bytes": d1_mean,
                "day2_mean_bytes": d2_mean,
                "day2_max_bytes": d2_max,
                "day2_rrc_max": d2_rrc_max,
            }
        )
    return suspects


POSSIBLE_DROP_MAX_RATIO = 0.25


def detect_cell_possible_sleeping_runs(
    slot_traffic: Sequence[Optional[int]],
    slot_avail: Sequence[Optional[int]],
    slot_rrc: Sequence[Optional[int]],
    decomm_slot: Optional[int],
    max_drop_ratio: float = POSSIBLE_DROP_MAX_RATIO,
) -> List[dict]:
    """Optional check for sharp Day 2 drops that do not reach zero.

    Kept separate from confirmed sleeping cells (never alters A5). Requires at
    least MIN_SLEEPING_SLOTS (1h) of contiguous available Day 2 readings with
    non-zero traffic <= max_drop_ratio of Day 1 traffic at the same time.
    """
    end_limit = TOTAL_SLOTS if decomm_slot is None else min(TOTAL_SLOTS, decomm_slot)
    candidate_runs: List[List[int]] = []
    cur: List[int] = []

    for s in range(DAY2_START_SLOT, end_limit):
        avail = slot_avail[s]
        traf = slot_traffic[s]
        d1_s = s - DAY2_START_SLOT
        d1_avail = slot_avail[d1_s]
        d1_traf = slot_traffic[d1_s]
        if (
            avail is not None
            and avail > 0
            and traf is not None
            and traf > 0
            and d1_avail is not None
            and d1_avail > 0
            and d1_traf is not None
            and d1_traf >= MIN_DAY1_MEDIAN_BYTES
            and traf <= max_drop_ratio * d1_traf
        ):
            cur.append(s)
        else:
            if len(cur) >= MIN_SLEEPING_SLOTS:
                candidate_runs.append(cur)
            cur = []
    if len(cur) >= MIN_SLEEPING_SLOTS:
        candidate_runs.append(cur)

    suspects: List[dict] = []
    for run in candidate_runs:
        d1_vals = [slot_traffic[s - DAY2_START_SLOT] or 0 for s in run]
        d2_vals = [slot_traffic[s] or 0 for s in run]
        d2_rrc_vals = [slot_rrc[s] or 0 for s in run if slot_rrc[s] is not None]

        d1_sorted = sorted(d1_vals)
        d1_median = d1_sorted[len(d1_sorted) // 2]
        d1_mean = sum(d1_vals) / len(d1_vals)
        d2_mean = sum(d2_vals) / len(d2_vals)
        d2_max = max(d2_vals)
        d2_rrc_max = max(d2_rrc_vals) if d2_rrc_vals else 0

        if d1_median < MIN_DAY1_MEDIAN_BYTES:
            continue
        if not (0 < d2_mean < max_drop_ratio * d1_median):
            continue
        # Exclude runs already strict enough to trigger confirmed sleeping detection
        if d2_mean <= MAX_DAY2_MEAN_BYTES and d2_mean < MAX_DAY2_TO_DAY1_RATIO * d1_median:
            continue

        suspects.append(
            {
                "start_slot": run[0],
                "end_slot": run[-1],
                "duration_slots": len(run),
                "day1_paired_slots": len(d1_vals),
                "day1_median_bytes": d1_median,
                "day1_mean_bytes": d1_mean,
                "day2_mean_bytes": d2_mean,
                "day2_max_bytes": d2_max,
                "day2_rrc_max": d2_rrc_max,
                "drop_ratio": round(d2_mean / d1_median, 4),
            }
        )
    return suspects
