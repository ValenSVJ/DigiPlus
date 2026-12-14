"""Streaming 4-worker multiprocessing pipeline for Night Shift Handover."""

from __future__ import annotations

import csv
import json
import multiprocessing as mp
import os
import time
import zlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from rules import (
    BYTES_PER_GB,
    DAY2_START_SLOT,
    MAX_LATENESS_SLOTS,
    SLOT_SECONDS,
    TOTAL_SLOTS,
    SlotReading,
    detect_cell_sleeping_runs,
    is_after_decommission,
    rule_r1_deduplicate,
    rule_r2_is_slot_finalisable,
    rule_r3_traffic_bytes,
    rule_r4_is_cell_down,
    rule_r5_cell_down_runs,
    rule_r5_merge_site_incidents,
    rule_r6_classify_incident,
    rule_r7_detect_vendor_prb_scales,
    rule_r7_scale_prb,
)

HANDOVER_REF = "NOC-8062"
NUM_WORKERS = 4
QUEUE_MAXSIZE = 512

UTC = timezone.utc
IST = timezone(timedelta(hours=5, minutes=30))
FEED_START_DT = datetime(2026, 12, 7, 0, 0, 0, tzinfo=UTC)
FEED_START_TS = int(FEED_START_DT.timestamp())


def parse_utc_ts(value: str) -> int:
    """Parse an ISO-8601 UTC timestamp like 2026-12-07T00:00:00Z to epoch seconds."""
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def parse_ist_ts(value: str) -> int:
    """Parse an IST timestamp like 2026-12-08 02:30 to UTC epoch seconds."""
    dt = datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=IST)
    return int(dt.timestamp())


def ts_to_slot(ts: int) -> int:
    """Convert UTC epoch seconds to 0-based 5-minute slot index."""
    return (ts - FEED_START_TS) // SLOT_SECONDS


def slot_to_utc_str(slot_idx: int) -> str:
    """Format slot start timestamp in UTC."""
    dt = FEED_START_DT + timedelta(seconds=slot_idx * SLOT_SECONDS)
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def slot_to_utc_iso(slot_idx: int) -> str:
    """Format slot start timestamp in ISO-8601 UTC."""
    dt = FEED_START_DT + timedelta(seconds=slot_idx * SLOT_SECONDS)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def slot_to_ist_str(slot_idx: int) -> str:
    """Format slot start timestamp in IST (UTC+05:30)."""
    dt = (FEED_START_DT + timedelta(seconds=slot_idx * SLOT_SECONDS)).astimezone(IST)
    return dt.strftime("%Y-%m-%d %H:%M IST")


def partition_for_cell(cell_id: str, num_workers: int = NUM_WORKERS) -> int:
    """Deterministic partition index by cell_id."""
    return zlib.crc32(cell_id.encode("utf-8")) % num_workers


def load_cells(cells_path: str) -> Dict[str, dict]:
    """Load cell metadata from cells.csv."""
    cells: Dict[str, dict] = {}
    with open(cells_path, "r", newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            decomm_str = row["decommissioned_at"].strip()
            decomm_ts = parse_utc_ts(decomm_str) if decomm_str else None
            decomm_slot = ts_to_slot(decomm_ts) if decomm_ts is not None else None
            cells[row["cell_id"]] = {
                "cell_id": row["cell_id"],
                "site_id": row["site_id"],
                "cluster": row["cluster"],
                "vendor": row["vendor"],
                "band_mhz": int(row["band_mhz"]),
                "status": row["status"],
                "decommissioned_at": decomm_str or None,
                "decomm_ts": decomm_ts,
                "decomm_slot": decomm_slot,
            }
    return cells


def load_maintenance(maint_path: str) -> List[dict]:
    """Load approved maintenance windows from maintenance.csv."""
    windows: List[dict] = []
    with open(maint_path, "r", newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            start_ts = parse_ist_ts(row["start_ist"].strip())
            end_ts = parse_ist_ts(row["end_ist"].strip())
            start_dt_utc = datetime.fromtimestamp(start_ts, tz=UTC)
            end_dt_utc = datetime.fromtimestamp(end_ts, tz=UTC)
            windows.append(
                {
                    "ticket": row["ticket"].strip(),
                    "site_id": row["site_id"].strip(),
                    "activity": row["activity"].strip(),
                    "start_ist": row["start_ist"].strip() + " IST",
                    "end_ist": row["end_ist"].strip() + " IST",
                    "start_utc": start_dt_utc.strftime("%Y-%m-%d %H:%M UTC"),
                    "end_utc": end_dt_utc.strftime("%Y-%m-%d %H:%M UTC"),
                    "start_ts": start_ts,
                    "end_ts": end_ts,
                    "start_slot": ts_to_slot(start_ts),
                    "end_slot": ts_to_slot(end_ts),
                }
            )
    return windows


class _CellAccumulator:
    """Per-cell streaming state inside a worker process."""

    __slots__ = (
        "meta",
        "pending",
        "next_finalise_slot",
        "prev_dl_bytes",
        "clean_readings",
        "duplicates_dropped",
        "total_bytes",
        "restarts",
        "vendor_prb_sum_raw",
        "vendor_prb_cnt",
        "down_slots",
        "slot_traffic",
        "slot_prb_raw",
        "slot_avail",
        "slot_rrc",
        "slot_drops",
        "slot_attempts",
    )

    def __init__(self, meta: dict) -> None:
        self.meta = meta
        self.pending: Dict[int, SlotReading] = {}
        self.next_finalise_slot = 0
        self.prev_dl_bytes: Optional[int] = None
        self.clean_readings = 0
        self.duplicates_dropped = 0
        self.total_bytes = 0
        self.restarts = 0
        self.vendor_prb_sum_raw = 0.0
        self.vendor_prb_cnt = 0
        self.down_slots: List[int] = []
        self.slot_traffic: List[Optional[int]] = [None] * TOTAL_SLOTS
        self.slot_prb_raw: List[Optional[float]] = [None] * TOTAL_SLOTS
        self.slot_avail: List[Optional[int]] = [None] * TOTAL_SLOTS
        self.slot_rrc: List[Optional[int]] = [None] * TOTAL_SLOTS
        self.slot_drops: List[Optional[int]] = [None] * TOTAL_SLOTS
        self.slot_attempts: List[Optional[int]] = [None] * TOTAL_SLOTS

    def ingest(self, reading: SlotReading) -> None:
        existing = self.pending.get(reading.slot_idx)
        winner, had_dup = rule_r1_deduplicate(existing, reading)
        self.pending[reading.slot_idx] = winner
        if had_dup:
            self.duplicates_dropped += 1

    def finalise_up_to(self, watermark_slot: Optional[int]) -> int:
        """Finalise all buffered slots safely older than the 2-hour window (or all if None)."""
        if not self.pending:
            return 0
        if watermark_slot is None:
            ready_slots = sorted(self.pending.keys())
        else:
            ready_slots = sorted(
                s for s in self.pending.keys() if rule_r2_is_slot_finalisable(s, watermark_slot)
            )
        finalised = 0
        for s in ready_slots:
            reading = self.pending.pop(s)
            self.clean_readings += 1
            traffic, restarted = rule_r3_traffic_bytes(
                self.prev_dl_bytes, reading.dl_bytes_total
            )
            self.prev_dl_bytes = reading.dl_bytes_total
            self.total_bytes += traffic
            if restarted:
                self.restarts += 1
            if reading.prb_raw is not None:
                self.vendor_prb_sum_raw += reading.prb_raw
                self.vendor_prb_cnt += 1
            if rule_r4_is_cell_down(reading.avail_sec):
                self.down_slots.append(s)

            if 0 <= s < TOTAL_SLOTS:
                self.slot_traffic[s] = traffic
                self.slot_prb_raw[s] = reading.prb_raw
                self.slot_avail[s] = reading.avail_sec
                self.slot_rrc[s] = reading.rrc_conn
                self.slot_drops[s] = reading.drop_calls
                self.slot_attempts[s] = reading.call_attempts
            finalised += 1
        return finalised


def _worker_main(
    worker_id: int,
    assigned_cells: Dict[str, dict],
    in_queue: mp.Queue,
    out_queue: mp.Queue,
) -> None:
    """Worker process consuming partitioned KPI rows and finalising slots past 2h lag."""
    accumulators: Dict[str, _CellAccumulator] = {
        cid: _CellAccumulator(meta) for cid, meta in assigned_cells.items()
    }
    vendor_max_prb: Dict[str, float] = {}
    rows_processed = 0
    finalised_slots_count = 0
    watermark_flushes = 0

    while True:
        msg = in_queue.get()
        tag = msg[0]
        if tag == "ROW":
            _, cell_id, slot_idx, seq, dl, prb_raw, rrc, drops, attempts, avail = msg
            rows_processed += 1
            if prb_raw is not None:
                vendor = accumulators[cell_id].meta["vendor"]
                prev_max = vendor_max_prb.get(vendor)
                if prev_max is None or prb_raw > prev_max:
                    vendor_max_prb[vendor] = prb_raw
            accumulators[cell_id].ingest(
                SlotReading(slot_idx, seq, dl, prb_raw, rrc, drops, attempts, avail)
            )
        elif tag == "WM":
            wm_slot = msg[1]
            watermark_flushes += 1
            for acc in accumulators.values():
                finalised_slots_count += acc.finalise_up_to(wm_slot)
        elif tag == "EOF":
            for acc in accumulators.values():
                finalised_slots_count += acc.finalise_up_to(None)
            break

    cell_results: Dict[str, dict] = {}
    cell_runs: List[Tuple[str, str, int, int]] = []
    sleeping_runs: List[dict] = []

    for cid, acc in accumulators.items():
        meta = acc.meta
        down_runs = rule_r5_cell_down_runs(acc.down_slots)
        for start_s, end_s in down_runs:
            cell_runs.append((meta["site_id"], cid, start_s, end_s))

        sleep_hits = detect_cell_sleeping_runs(
            acc.slot_traffic,
            acc.slot_avail,
            acc.slot_rrc,
            meta["decomm_slot"],
        )
        for hit in sleep_hits:
            sleeping_runs.append(
                {
                    "cell_id": cid,
                    "site_id": meta["site_id"],
                    "cluster": meta["cluster"],
                    "vendor": meta["vendor"],
                    "band_mhz": meta["band_mhz"],
                    **hit,
                }
            )

        cell_results[cid] = {
            "clean_readings": acc.clean_readings,
            "duplicates_dropped": acc.duplicates_dropped,
            "total_bytes": acc.total_bytes,
            "restarts": acc.restarts,
            "prb_sum_raw": acc.vendor_prb_sum_raw,
            "prb_cnt": acc.vendor_prb_cnt,
            "down_slots": acc.down_slots,
            "slot_traffic": acc.slot_traffic,
            "slot_prb_raw": acc.slot_prb_raw,
            "slot_avail": acc.slot_avail,
            "slot_rrc": acc.slot_rrc,
            "slot_drops": acc.slot_drops,
            "slot_attempts": acc.slot_attempts,
        }

    out_queue.put(
        {
            "worker_id": worker_id,
            "rows_processed": rows_processed,
            "finalised_slots": finalised_slots_count,
            "watermark_flushes": watermark_flushes,
            "vendor_max_prb": vendor_max_prb,
            "cell_runs": cell_runs,
            "sleeping_runs": sleeping_runs,
            "cell_results": cell_results,
        }
    )


def _format_answers_json(answers: dict) -> str:
    """Serialize answers.json preserving exactly 2 decimal places on A2 and A4."""
    return (
        "{\n"
        f'  "handover_ref": {json.dumps(answers["handover_ref"])},\n'
        f'  "A1": {answers["A1"]},\n'
        f'  "A2": {answers["A2"]:.2f},\n'
        f'  "A3": {answers["A3"]},\n'
        f'  "A4": {answers["A4"]:.2f},\n'
        f'  "A5": {json.dumps(answers["A5"])}\n'
        "}\n"
    )


def _build_cell_timeline_states(
    meta: dict,
    slot_avail: List[Optional[int]],
    sleep_windows: List[Tuple[int, int]],
) -> List[int]:
    """Encode 576-slot status per cell: 0=missing, 1=up, 2=down, 3=sleeping, 4=decomm."""
    states = [0] * TOTAL_SLOTS
    decomm_slot = meta["decomm_slot"]
    sleep_set = set()
    for a, b in sleep_windows:
        for s in range(a, b + 1):
            sleep_set.add(s)

    for s in range(TOTAL_SLOTS):
        slot_ts = FEED_START_TS + s * SLOT_SECONDS
        if is_after_decommission(slot_ts, meta["decomm_ts"]):
            states[s] = 4
            continue
        avail = slot_avail[s]
        if avail is None:
            states[s] = 0
        elif rule_r4_is_cell_down(avail):
            states[s] = 2
        elif s in sleep_set:
            states[s] = 3
        else:
            states[s] = 1
    return states


def run_pipeline(data_dir: str = "given_data", answers_path: str = "answers.json") -> dict:
    """Execute the full streaming pipeline, write answers.json, and return console state."""
    t0 = time.perf_counter()

    cells_path = os.path.join(data_dir, "cells.csv")
    maint_path = os.path.join(data_dir, "maintenance.csv")
    kpi_path = os.path.join(data_dir, "kpi_5min.csv")

    cells = load_cells(cells_path)
    maint_windows = load_maintenance(maint_path)
    maint_by_site: Dict[str, List[dict]] = defaultdict(list)
    for win in maint_windows:
        maint_by_site[win["site_id"]].append(win)

    partitioned_cells: List[Dict[str, dict]] = [{} for _ in range(NUM_WORKERS)]
    for cid, meta in cells.items():
        partitioned_cells[partition_for_cell(cid)][cid] = meta

    ctx = mp.get_context("spawn")
    in_queues = [ctx.Queue(maxsize=QUEUE_MAXSIZE) for _ in range(NUM_WORKERS)]
    out_queue = ctx.Queue()

    workers = [
        ctx.Process(
            target=_worker_main,
            args=(wid, partitioned_cells[wid], in_queues[wid], out_queue),
            name=f"kpi-worker-{wid}",
        )
        for wid in range(NUM_WORKERS)
    ]
    for w in workers:
        w.start()

    rows_read = 0
    watermark_slot = -1
    max_lag_slots = 0
    late_rows_count = 0
    wm_broadcasts = 0

    ts_slot_cache: Dict[str, int] = {}
    with open(kpi_path, "r", newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            rows_read += 1
            ts_str = row["ts"]
            slot_idx = ts_slot_cache.get(ts_str)
            if slot_idx is None:
                slot_idx = ts_to_slot(parse_utc_ts(ts_str))
                ts_slot_cache[ts_str] = slot_idx
            if slot_idx > watermark_slot:
                watermark_slot = slot_idx
                wm_broadcasts += 1
                for q in in_queues:
                    q.put(("WM", watermark_slot))
            else:
                lag = watermark_slot - slot_idx
                if lag > 0:
                    late_rows_count += 1
                    if lag > max_lag_slots:
                        max_lag_slots = lag

            prb_str = row["prb_util"]
            cid = row["cell_id"]
            in_queues[partition_for_cell(cid)].put(
                (
                    "ROW",
                    cid,
                    slot_idx,
                    int(row["ingest_seq"]),
                    int(row["dl_bytes_total"]),
                    float(prb_str) if prb_str != "" else None,
                    int(row["rrc_conn"]),
                    int(row["drop_calls"]),
                    int(row["call_attempts"]),
                    int(row["avail_sec"]),
                )
            )

    for q in in_queues:
        q.put(("EOF", None))

    worker_outputs = [out_queue.get() for _ in range(NUM_WORKERS)]
    for w in workers:
        w.join()

    # Global vendor PRB scale detection (R7)
    global_vendor_max_prb: Dict[str, float] = {}
    all_cell_runs: List[Tuple[str, str, int, int]] = []
    raw_sleeping_runs: List[dict] = []
    cell_results: Dict[str, dict] = {}
    worker_stats: List[dict] = []

    for wout in sorted(worker_outputs, key=lambda x: x["worker_id"]):
        worker_stats.append(
            {
                "worker_id": wout["worker_id"],
                "cells": len(partitioned_cells[wout["worker_id"]]),
                "rows_processed": wout["rows_processed"],
                "finalised_slots": wout["finalised_slots"],
            }
        )
        for v, vmax in wout["vendor_max_prb"].items():
            if v not in global_vendor_max_prb or vmax > global_vendor_max_prb[v]:
                global_vendor_max_prb[v] = vmax
        all_cell_runs.extend(wout["cell_runs"])
        raw_sleeping_runs.extend(wout["sleeping_runs"])
        cell_results.update(wout["cell_results"])

    vendor_scales = rule_r7_detect_vendor_prb_scales(global_vendor_max_prb)

    # Aggregate A1, A2, A4 and per-vendor PRB stats
    a1_clean_readings = 0
    total_duplicates = 0
    total_bytes = 0
    total_restarts = 0
    prb_sum_pct = 0.0
    prb_cnt = 0
    vendor_prb_agg: Dict[str, List[float]] = defaultdict(lambda: [0.0, 0])

    for cid, meta in cells.items():
        cres = cell_results[cid]
        v = meta["vendor"]
        scale = vendor_scales.get(v, 1.0)
        a1_clean_readings += cres["clean_readings"]
        total_duplicates += cres["duplicates_dropped"]
        total_bytes += cres["total_bytes"]
        total_restarts += cres["restarts"]
        scaled_sum = cres["prb_sum_raw"] * scale
        prb_sum_pct += scaled_sum
        prb_cnt += cres["prb_cnt"]
        vendor_prb_agg[v][0] += scaled_sum
        vendor_prb_agg[v][1] += cres["prb_cnt"]

    a2_total_gb = round(total_bytes / BYTES_PER_GB, 2)
    a4_mean_prb = round(prb_sum_pct / prb_cnt, 2) if prb_cnt else 0.0

    # R5 & R6: Merge site incidents and classify planned vs unplanned
    merged_site_incidents = rule_r5_merge_site_incidents(all_cell_runs)
    incidents: List[dict] = []
    matched_tickets = set()
    planned_count = 0
    unplanned_count = 0

    for idx, inc in enumerate(merged_site_incidents, start=1):
        site_id = inc["site_id"]
        start_slot = inc["start_slot"]
        end_slot = inc["end_slot"]
        duration_slots = end_slot - start_slot + 1
        inc_start_ts = FEED_START_TS + start_slot * SLOT_SECONDS
        inc_end_ts = FEED_START_TS + (end_slot + 1) * SLOT_SECONDS

        is_planned, matched_win = rule_r6_classify_incident(
            inc_start_ts, inc_end_ts, maint_by_site.get(site_id, [])
        )
        if is_planned and matched_win is not None:
            planned_count += 1
            matched_tickets.add(matched_win["ticket"])
            ticket = matched_win["ticket"]
            activity = matched_win["activity"]
            reason = f"Planned maintenance ({ticket}: {activity})"
        else:
            unplanned_count += 1
            ticket = None
            activity = None
            site_wins = maint_by_site.get(site_id, [])
            if site_wins:
                reason = "Outage outside approved maintenance window"
            else:
                reason = f"Unplanned outage across {len(inc['cells'])} sector(s) (avail_sec = 0)"

        first_cell_meta = cells[inc["cells"][0]]
        severity_score = (0 if is_planned else 10000) + len(inc["cells"]) * 1000 + duration_slots * 10

        incidents.append(
            {
                "id": f"INC-{idx:03d}",
                "kind": "incident",
                "site_id": site_id,
                "cluster": first_cell_meta["cluster"],
                "vendor": first_cell_meta["vendor"],
                "cells": inc["cells"],
                "cell_count": len(inc["cells"]),
                "start_slot": start_slot,
                "end_slot": end_slot,
                "start_utc": slot_to_utc_str(start_slot),
                "end_utc": slot_to_utc_str(end_slot + 1),
                "start_ist": slot_to_ist_str(start_slot),
                "end_ist": slot_to_ist_str(end_slot + 1),
                "duration_slots": duration_slots,
                "duration_min": duration_slots * 5,
                "planned": is_planned,
                "ticket": ticket,
                "activity": activity,
                "severity_score": severity_score,
                "reason": reason,
            }
        )

    # Sort incidents by severity (unplanned first, then affected cells & duration)
    incidents.sort(key=lambda x: (-x["severity_score"], x["start_slot"], x["site_id"]))

    # Annotate maintenance windows with observed status
    enriched_windows: List[dict] = []
    for win in maint_windows:
        enriched_windows.append(
            {
                "ticket": win["ticket"],
                "site_id": win["site_id"],
                "activity": win["activity"],
                "start_ist": win["start_ist"],
                "end_ist": win["end_ist"],
                "start_utc": win["start_utc"],
                "end_utc": win["end_utc"],
                "start_slot": win["start_slot"],
                "end_slot": win["end_slot"],
                "matched_incident": win["ticket"] in matched_tickets,
            }
        )

    # Sleeping cell suspects
    sleeping_suspects: List[dict] = []
    sleep_windows_by_cell: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
    for hit in sorted(raw_sleeping_runs, key=lambda x: (-x["duration_slots"], x["cell_id"])):
        cid = hit["cell_id"]
        start_slot = hit["start_slot"]
        end_slot = hit["end_slot"]
        duration_slots = hit["duration_slots"]
        sleep_windows_by_cell[cid].append((start_slot, end_slot))
        d1_med_mb = round(hit["day1_median_bytes"] / 1_000_000, 1)
        d2_mean_mb = round(hit["day2_mean_bytes"] / 1_000_000, 2)
        severity_score = 20000 + duration_slots * 50 + int(d1_med_mb)
        sleeping_suspects.append(
            {
                "id": f"SLP-{cid}",
                "kind": "sleeping",
                "cell_id": cid,
                "cells": [cid],
                "site_id": hit["site_id"],
                "cluster": hit["cluster"],
                "vendor": hit["vendor"],
                "band_mhz": hit["band_mhz"],
                "start_slot": start_slot,
                "end_slot": end_slot,
                "start_utc": slot_to_utc_str(start_slot),
                "end_utc": slot_to_utc_str(end_slot + 1),
                "start_ist": slot_to_ist_str(start_slot),
                "end_ist": slot_to_ist_str(end_slot + 1),
                "duration_slots": duration_slots,
                "duration_min": duration_slots * 5,
                "day1_median_mb": d1_med_mb,
                "day2_mean_mb": d2_mean_mb,
                "day2_rrc_max": hit["day2_rrc_max"],
                "severity_score": severity_score,
                "reason": (
                    f"Available (avail_sec>0) with {d2_mean_mb:.2f} MB/slot & {hit['day2_rrc_max']} RRC "
                    f"vs {d1_med_mb:.1f} MB/slot Day 1 baseline"
                ),
            }
        )

    sleeping_cell_ids = sorted({s["cell_id"] for s in sleeping_suspects})
    a5_sleeping_csv = ",".join(sleeping_cell_ids)

    answers = {
        "handover_ref": HANDOVER_REF,
        "A1": a1_clean_readings,
        "A2": a2_total_gb,
        "A3": unplanned_count,
        "A4": a4_mean_prb,
        "A5": a5_sleeping_csv,
    }

    with open(answers_path, "w", encoding="utf-8") as fh:
        fh.write(_format_answers_json(answers))

    # Build compact UI payloads per cell
    cell_incident_counts: Dict[str, int] = defaultdict(int)
    cell_unplanned_counts: Dict[str, int] = defaultdict(int)
    for inc in incidents:
        for cid in inc["cells"]:
            cell_incident_counts[cid] += 1
            if not inc["planned"]:
                cell_unplanned_counts[cid] += 1

    cell_summaries: List[dict] = []
    timeline_rows: List[dict] = []
    cell_series: Dict[str, dict] = {}

    for cid in sorted(cells.keys(), key=lambda c: (cells[c]["site_id"], c)):
        meta = cells[cid]
        cres = cell_results[cid]
        scale = vendor_scales.get(meta["vendor"], 1.0)
        mean_prb = (
            round((cres["prb_sum_raw"] * scale) / cres["prb_cnt"], 2)
            if cres["prb_cnt"]
            else 0.0
        )
        traf_gb = round(cres["total_bytes"] / BYTES_PER_GB, 2)
        is_sleeping = cid in sleep_windows_by_cell
        has_incident = cell_incident_counts[cid] > 0
        has_unplanned = cell_unplanned_counts[cid] > 0
        is_decomm = meta["decomm_slot"] is not None
        is_problem = is_sleeping or has_incident

        states = _build_cell_timeline_states(
            meta, cres["slot_avail"], sleep_windows_by_cell.get(cid, [])
        )
        maint_slots = [
            [max(0, w["start_slot"]), min(TOTAL_SLOTS, w["end_slot"]), w["ticket"]]
            for w in maint_by_site.get(meta["site_id"], [])
            if w["end_slot"] > 0 and w["start_slot"] < TOTAL_SLOTS
        ]

        cell_summaries.append(
            {
                "cell_id": cid,
                "site_id": meta["site_id"],
                "cluster": meta["cluster"],
                "vendor": meta["vendor"],
                "band_mhz": meta["band_mhz"],
                "status": meta["status"],
                "decommissioned_at": meta["decommissioned_at"],
                "decomm_slot": meta["decomm_slot"],
                "traffic_gb": traf_gb,
                "mean_prb": mean_prb,
                "is_sleeping": is_sleeping,
                "has_incident": has_incident,
                "has_unplanned": has_unplanned,
                "is_decommissioned": is_decomm,
                "is_problem": is_problem,
            }
        )

        timeline_rows.append(
            {
                "cell_id": cid,
                "site_id": meta["site_id"],
                "cluster": meta["cluster"],
                "vendor": meta["vendor"],
                "band_mhz": meta["band_mhz"],
                "is_problem": is_problem,
                "is_sleeping": is_sleeping,
                "has_unplanned": has_unplanned,
                "is_decommissioned": is_decomm,
                "states": states,
                "maint": maint_slots,
            }
        )

        cell_series[cid] = {
            "traffic_mb": [
                round(v / 1_000_000, 3) if v is not None else None
                for v in cres["slot_traffic"]
            ],
            "prb": [
                round(rule_r7_scale_prb(v, scale), 2) if v is not None else None
                for v in cres["slot_prb_raw"]
            ],
            "avail_sec": cres["slot_avail"],
            "rrc_conn": cres["slot_rrc"],
            "drop_calls": cres["slot_drops"],
            "call_attempts": cres["slot_attempts"],
        }

    elapsed = time.perf_counter() - t0
    vendor_diag = {}
    for v in sorted(global_vendor_max_prb.keys()):
        v_sum, v_cnt = vendor_prb_agg[v]
        vendor_diag[v] = {
            "raw_max": global_vendor_max_prb[v],
            "detected_scale": "ratio (0-1 -> x100)" if vendor_scales[v] == 100.0 else "percent (0-100)",
            "mean_prb_pct": round(v_sum / v_cnt, 2) if v_cnt else 0.0,
            "count": v_cnt,
        }

    diagnostics = {
        "elapsed_sec": round(elapsed, 2),
        "rows_read": rows_read,
        "clean_readings_a1": a1_clean_readings,
        "duplicates_dropped_r1": total_duplicates,
        "late_rows_seen": late_rows_count,
        "max_lateness_slots": max_lag_slots,
        "max_lateness_min": max_lag_slots * 5,
        "watermark_broadcasts": wm_broadcasts,
        "counter_restarts_r3": total_restarts,
        "planned_incidents": planned_count,
        "unplanned_incidents_a3": unplanned_count,
        "sleeping_cells_count": len(sleeping_cell_ids),
        "decommissioned_cells": sum(1 for c in cells.values() if c["decomm_slot"] is not None),
        "vendor_prb": vendor_diag,
        "workers": worker_stats,
    }

    return {
        "handover_ref": HANDOVER_REF,
        "answers": answers,
        "diagnostics": diagnostics,
        "cells": cell_summaries,
        "maintenance_windows": enriched_windows,
        "incidents": incidents,
        "sleeping_suspects": sleeping_suspects,
        "timeline": timeline_rows,
        "cell_series": cell_series,
    }


def print_diagnostics(state: dict) -> None:
    """Print clear pipeline diagnostics and headline answers to stdout."""
    ans = state["answers"]
    diag = state["diagnostics"]
    print("=== Night Shift Handover Pipeline Diagnostics ===")
    print(f"Handover Ref      : {ans['handover_ref']}")
    print(f"Elapsed           : {diag['elapsed_sec']:.2f}s (4 workers, bounded queue={QUEUE_MAXSIZE})")
    print(f"Rows read (stream): {diag['rows_read']}")
    print(f"Duplicates (R1)   : {diag['duplicates_dropped_r1']} dropped -> A1 = {ans['A1']}")
    print(
        f"Late arrivals (R2): {diag['late_rows_seen']} rows, "
        f"max lag = {diag['max_lateness_slots']} slots ({diag['max_lateness_min']} min <= 120 min)"
    )
    print(f"Counter restarts  : {diag['counter_restarts_r3']} -> A2 = {ans['A2']:.2f} GB")
    print(
        f"Incidents (R5/R6) : {diag['planned_incidents']} planned, "
        f"{diag['unplanned_incidents_a3']} unplanned -> A3 = {ans['A3']}"
    )
    print(f"Mean PRB % (R7)   : A4 = {ans['A4']:.2f}%")
    for v, info in diag["vendor_prb"].items():
        print(
            f"  Vendor {v:7s}: raw_max={info['raw_max']} | {info['detected_scale']} | "
            f"mean={info['mean_prb_pct']:.2f}% (n={info['count']})"
        )
    print(f"Sleeping cells    : A5 = {ans['A5']}")
    print(f"Decommissioned    : {diag['decommissioned_cells']} cells")
    for w in diag["workers"]:
        print(
            f"  Worker {w['worker_id']}: cells={w['cells']}, "
            f"rows={w['rows_processed']}, finalised={w['finalised_slots']}"
        )
    print("=================================================")


if __name__ == "__main__":
    pipeline_state = run_pipeline()
    print_diagnostics(pipeline_state)
