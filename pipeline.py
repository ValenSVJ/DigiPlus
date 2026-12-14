"""Streaming 4-worker pipeline and incremental late-row checkpointing."""

from __future__ import annotations

import csv
import json
import logging
import math
import multiprocessing as mp
import os
import pickle
import queue
import time
import zlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from rules import (
    BYTES_PER_GB,
    DAY2_START_SLOT,
    MIN_CONSECUTIVE_DOWN_SLOTS,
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
DEFAULT_CHECKPOINT_PATH = "checkpoint.pkl"

logger = logging.getLogger("noc.pipeline")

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


def _parse_kpi_row(
    row: dict,
    cells: Dict[str, dict],
    ts_slot_cache: Dict[str, int],
) -> Tuple[str, int, int, int, Optional[float], int, int, int, int]:
    """Validate and parse a raw CSV KPI row into a typed tuple.

    Raises ValueError/TypeError/KeyError on missing columns, unknown cell_id,
    invalid timestamp, or out-of-range numeric values.
    """
    if None in row:
        raise ValueError("Extra unexpected CSV columns")
    required = (
        "ts",
        "cell_id",
        "ingest_seq",
        "dl_bytes_total",
        "prb_util",
        "rrc_conn",
        "drop_calls",
        "call_attempts",
        "avail_sec",
    )
    for key in required:
        if row.get(key) is None:
            raise ValueError(f"Missing column {key!r}")

    cid = row["cell_id"].strip()
    if cid not in cells:
        raise ValueError(f"Unknown cell_id {cid!r}")

    ts_str = row["ts"].strip()
    slot_idx = ts_slot_cache.get(ts_str)
    if slot_idx is None:
        slot_idx = ts_to_slot(parse_utc_ts(ts_str))
        if not (0 <= slot_idx < TOTAL_SLOTS):
            raise ValueError(f"Timestamp outside feed window: {ts_str!r}")
        ts_slot_cache[ts_str] = slot_idx

    seq = int(row["ingest_seq"])
    dl = int(row["dl_bytes_total"])
    if seq < 0 or dl < 0:
        raise ValueError("Negative sequence or byte counter")

    prb_str = row["prb_util"].strip()
    prb_raw: Optional[float] = None
    if prb_str != "":
        prb_raw = float(prb_str)
        if not math.isfinite(prb_raw) or prb_raw < 0.0:
            raise ValueError(f"Invalid prb_util {prb_str!r}")

    rrc = int(row["rrc_conn"])
    drops = int(row["drop_calls"])
    attempts = int(row["call_attempts"])
    avail = int(row["avail_sec"])
    if rrc < 0 or drops < 0 or attempts < 0 or not (0 <= avail <= SLOT_SECONDS):
        raise ValueError("KPI counter out of valid bounds")

    return cid, slot_idx, seq, dl, prb_raw, rrc, drops, attempts, avail


def slot_to_utc_str(slot_idx: int) -> str:
    """Format slot start timestamp in UTC."""
    dt = FEED_START_DT + timedelta(seconds=slot_idx * SLOT_SECONDS)
    return dt.strftime("%Y-%m-%d %H:%M UTC")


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
        "slot_records",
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
        self.slot_records: Dict[int, tuple] = {}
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
        """Finalise buffered slots safely older than the 2-hour window (or all if None)."""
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
            self.slot_records[s] = (
                reading.ingest_seq,
                reading.dl_bytes_total,
                reading.prb_raw,
                reading.rrc_conn,
                reading.drop_calls,
                reading.call_attempts,
                reading.avail_sec,
            )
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


def _recompute_cell_from_slots(
    slot_records: Dict[int, tuple],
    prev_duplicates_dropped: int = 0,
) -> dict:
    """Recompute traffic deltas, PRB raw sums, and slot arrays for one cell in time order."""
    prev_dl: Optional[int] = None
    clean_readings = 0
    total_bytes = 0
    restarts = 0
    prb_sum_raw = 0.0
    prb_cnt = 0
    down_slots: List[int] = []

    slot_traffic: List[Optional[int]] = [None] * TOTAL_SLOTS
    slot_prb_raw: List[Optional[float]] = [None] * TOTAL_SLOTS
    slot_avail: List[Optional[int]] = [None] * TOTAL_SLOTS
    slot_rrc: List[Optional[int]] = [None] * TOTAL_SLOTS
    slot_drops: List[Optional[int]] = [None] * TOTAL_SLOTS
    slot_attempts: List[Optional[int]] = [None] * TOTAL_SLOTS

    for s in sorted(slot_records.keys()):
        _, dl, prb_raw, rrc, drops, attempts, avail = slot_records[s]
        clean_readings += 1
        traffic, restarted = rule_r3_traffic_bytes(prev_dl, dl)
        prev_dl = dl
        total_bytes += traffic
        if restarted:
            restarts += 1
        if prb_raw is not None:
            prb_sum_raw += prb_raw
            prb_cnt += 1
        if rule_r4_is_cell_down(avail):
            down_slots.append(s)

        if 0 <= s < TOTAL_SLOTS:
            slot_traffic[s] = traffic
            slot_prb_raw[s] = prb_raw
            slot_avail[s] = avail
            slot_rrc[s] = rrc
            slot_drops[s] = drops
            slot_attempts[s] = attempts

    return {
        "clean_readings": clean_readings,
        "duplicates_dropped": prev_duplicates_dropped,
        "total_bytes": total_bytes,
        "restarts": restarts,
        "prb_sum_raw": prb_sum_raw,
        "prb_cnt": prb_cnt,
        "down_slots": down_slots,
        "slot_traffic": slot_traffic,
        "slot_prb_raw": slot_prb_raw,
        "slot_avail": slot_avail,
        "slot_rrc": slot_rrc,
        "slot_drops": slot_drops,
        "slot_attempts": slot_attempts,
    }


def _worker_main(
    worker_id: int,
    assigned_cells: Dict[str, dict],
    in_queue: mp.Queue,
    out_queue: mp.Queue,
) -> None:
    """Worker process consuming partitioned KPI rows and finalising slots past 2h lag."""
    try:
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
        cell_slots: Dict[str, Dict[int, tuple]] = {}

        for cid, acc in accumulators.items():
            cell_slots[cid] = acc.slot_records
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
            (
                "OK",
                {
                    "worker_id": worker_id,
                    "rows_processed": rows_processed,
                    "finalised_slots": finalised_slots_count,
                    "watermark_flushes": watermark_flushes,
                    "vendor_max_prb": vendor_max_prb,
                    "cell_slots": cell_slots,
                    "cell_results": cell_results,
                },
            )
        )
    except Exception as exc:
        try:
            out_queue.put(("ERR", worker_id, f"{type(exc).__name__}: {exc}"))
        except Exception:
            pass
        raise


def _terminate_workers(workers: List[mp.Process]) -> None:
    """Terminate and join any remaining live worker processes after a failure."""
    for w in workers:
        if w.is_alive():
            w.terminate()
    for w in workers:
        w.join(timeout=2.0)


def _check_dead_workers(workers: List[mp.Process], finished_ids: set) -> None:
    """Raise RuntimeError if any unfinished worker exited abnormally."""
    for wid, w in enumerate(workers):
        if wid in finished_ids:
            continue
        if not w.is_alive() and w.exitcode not in (0, None):
            _terminate_workers(workers)
            raise RuntimeError(
                f"Worker {wid} ({w.name}) crashed unexpectedly with exit code {w.exitcode}"
            )


def _put_with_worker_guard(
    q: mp.Queue,
    item: tuple,
    workers: List[mp.Process],
) -> None:
    """Enqueue item onto bounded queue without deadlocking if a worker dies."""
    while True:
        try:
            q.put(item, timeout=0.5)
            return
        except queue.Full:
            _check_dead_workers(workers, set())


def _collect_worker_outputs(
    out_queue: mp.Queue,
    workers: List[mp.Process],
) -> List[dict]:
    """Collect worker results or fail clearly if any worker crashes."""
    results: List[dict] = []
    finished_ids = set()
    while len(results) < len(workers):
        try:
            msg = out_queue.get(timeout=0.5)
        except queue.Empty:
            _check_dead_workers(workers, finished_ids)
            continue

        tag = msg[0]
        if tag == "ERR":
            _, wid, err_text = msg
            _terminate_workers(workers)
            raise RuntimeError(f"Worker {wid} crashed: {err_text}")
        if tag == "OK":
            payload = msg[1]
            finished_ids.add(payload["worker_id"])
            results.append(payload)

    for wid, w in enumerate(workers):
        w.join(timeout=5.0)
        if w.exitcode not in (0, None):
            _terminate_workers(workers)
            raise RuntimeError(
                f"Worker {wid} ({w.name}) exited with non-zero code {w.exitcode}"
            )
    return results


def _format_answers_json(answers: dict) -> str:
    """Serialize answers.json preserving 2 decimal places on GB and PRB figures."""
    lines = [
        "{",
        f'  "handover_ref": {json.dumps(answers["handover_ref"])},',
        f'  "A1": {answers["A1"]},',
        f'  "A2": {answers["A2"]:.2f},',
        f'  "A3": {answers["A3"]},',
        f'  "A4": {answers["A4"]:.2f},',
        f'  "A5": {json.dumps(answers["A5"])}' + ("," if "A6" in answers else ""),
    ]
    if "A6" in answers:
        lines.append(f'  "A6": {answers["A6"]:.2f},')
        lines.append(f'  "A7": {answers["A7"]}')
    lines.append("}")
    return "\n".join(lines) + "\n"


def _build_cell_timeline_states(
    meta: dict,
    slot_avail: List[Optional[int]],
    sleep_windows: List[Tuple[int, int]],
) -> List[int]:
    """Encode 576-slot status per cell: 0=missing, 1=up, 2=down, 3=sleeping, 4=decomm."""
    states = [0] * TOTAL_SLOTS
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


def _assemble_console_state(
    cells: Dict[str, dict],
    maint_windows: List[dict],
    cell_results: Dict[str, dict],
    global_vendor_max_prb: Dict[str, float],
    min_down_slots: int,
    elapsed_sec: float,
    base_diag: dict,
    baseline_answers: Optional[dict] = None,
    late_diag: Optional[dict] = None,
) -> dict:
    """Compute aggregates, incidents (R5/R6), sleeping cells, and UI payloads."""
    maint_by_site: Dict[str, List[dict]] = defaultdict(list)
    for win in maint_windows:
        maint_by_site[win["site_id"]].append(win)

    vendor_scales = rule_r7_detect_vendor_prb_scales(global_vendor_max_prb)

    clean_readings = 0
    total_duplicates = 0
    total_bytes = 0
    total_restarts = 0
    prb_sum_pct = 0.0
    prb_cnt = 0
    vendor_prb_agg: Dict[str, List[float]] = defaultdict(lambda: [0.0, 0])

    all_cell_runs: List[Tuple[str, str, int, int]] = []
    raw_sleeping_runs: List[dict] = []

    for cid, meta in cells.items():
        cres = cell_results[cid]
        v = meta["vendor"]
        scale = vendor_scales.get(v, 1.0)
        clean_readings += cres["clean_readings"]
        total_duplicates += cres["duplicates_dropped"]
        total_bytes += cres["total_bytes"]
        total_restarts += cres["restarts"]
        scaled_sum = cres["prb_sum_raw"] * scale
        prb_sum_pct += scaled_sum
        prb_cnt += cres["prb_cnt"]
        vendor_prb_agg[v][0] += scaled_sum
        vendor_prb_agg[v][1] += cres["prb_cnt"]

        down_runs = rule_r5_cell_down_runs(cres["down_slots"], min_consecutive=min_down_slots)
        for start_s, end_s in down_runs:
            all_cell_runs.append((meta["site_id"], cid, start_s, end_s))

        sleep_hits = detect_cell_sleeping_runs(
            cres["slot_traffic"],
            cres["slot_avail"],
            cres["slot_rrc"],
            meta["decomm_slot"],
        )
        for hit in sleep_hits:
            raw_sleeping_runs.append(
                {
                    "cell_id": cid,
                    "site_id": meta["site_id"],
                    "cluster": meta["cluster"],
                    "vendor": meta["vendor"],
                    "band_mhz": meta["band_mhz"],
                    **hit,
                }
            )

    post_total_gb = round(total_bytes / BYTES_PER_GB, 2)
    post_mean_prb = round(prb_sum_pct / prb_cnt, 2) if prb_cnt else 0.0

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

    incidents.sort(key=lambda x: (-x["severity_score"], x["start_slot"], x["site_id"]))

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
    sleeping_csv = ",".join(sleeping_cell_ids)

    if baseline_answers is None:
        answers = {
            "handover_ref": HANDOVER_REF,
            "A1": clean_readings,
            "A2": post_total_gb,
            "A3": unplanned_count,
            "A4": post_mean_prb,
            "A5": sleeping_csv,
        }
    else:
        answers = {
            **baseline_answers,
            "A6": post_total_gb,
            "A7": unplanned_count,
        }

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
        **base_diag,
        "elapsed_sec": round(elapsed_sec, 2),
        "clean_readings": clean_readings,
        "duplicates_dropped_r1": total_duplicates,
        "counter_restarts_r3": total_restarts,
        "min_down_slots_r5": min_down_slots,
        "planned_incidents": planned_count,
        "unplanned_incidents": unplanned_count,
        "post_total_traffic_gb": post_total_gb,
        "post_mean_prb_pct": post_mean_prb,
        "sleeping_cells_count": len(sleeping_cell_ids),
        "decommissioned_cells": sum(1 for c in cells.values() if c["decomm_slot"] is not None),
        "vendor_prb": vendor_diag,
    }
    if late_diag is not None:
        diagnostics["late_update"] = late_diag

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


def save_checkpoint(
    checkpoint_path: str,
    cells: Dict[str, dict],
    maint_windows: List[dict],
    vendor_max_prb: Dict[str, float],
    baseline_answers: dict,
    cell_slots: Dict[str, Dict[int, tuple]],
    cell_results: Dict[str, dict],
    base_diag: dict,
) -> None:
    """Persist per-cell/slot checkpoint so late arrivals never re-read kpi_5min.csv."""
    payload = {
        "version": 1,
        "cells": cells,
        "maintenance_windows": maint_windows,
        "vendor_max_prb": vendor_max_prb,
        "baseline_answers": baseline_answers,
        "cell_slots": cell_slots,
        "cell_results": cell_results,
        "base_diag": base_diag,
    }
    tmp_path = f"{checkpoint_path}.tmp"
    with open(tmp_path, "wb") as fh:
        pickle.dump(payload, fh, protocol=pickle.HIGHEST_PROTOCOL)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, checkpoint_path)


def run_pipeline(
    data_dir: str = "given_data",
    answers_path: str = "answers.json",
    checkpoint_path: str = DEFAULT_CHECKPOINT_PATH,
    worker_fn=_worker_main,
) -> dict:
    """Execute initial streaming pipeline, save checkpoint, write answers.json."""
    t0 = time.perf_counter()

    cells_path = os.path.join(data_dir, "cells.csv")
    maint_path = os.path.join(data_dir, "maintenance.csv")
    kpi_path = os.path.join(data_dir, "kpi_5min.csv")

    cells = load_cells(cells_path)
    maint_windows = load_maintenance(maint_path)

    partitioned_cells: List[Dict[str, dict]] = [{} for _ in range(NUM_WORKERS)]
    for cid, meta in cells.items():
        partitioned_cells[partition_for_cell(cid)][cid] = meta

    ctx = mp.get_context("spawn")
    in_queues = [ctx.Queue(maxsize=QUEUE_MAXSIZE) for _ in range(NUM_WORKERS)]
    out_queue = ctx.Queue()

    workers = [
        ctx.Process(
            target=worker_fn,
            args=(wid, partitioned_cells[wid], in_queues[wid], out_queue),
            name=f"kpi-worker-{wid}",
        )
        for wid in range(NUM_WORKERS)
    ]
    for w in workers:
        w.start()

    rows_read = 0
    malformed_rows = 0
    watermark_slot = -1
    max_lag_slots = 0
    late_rows_count = 0
    wm_broadcasts = 0

    ts_slot_cache: Dict[str, int] = {}
    try:
        with open(kpi_path, "r", newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            for row_num, row in enumerate(reader, start=2):
                rows_read += 1
                try:
                    cid, slot_idx, seq, dl, prb_raw, rrc, drops, attempts, avail = (
                        _parse_kpi_row(row, cells, ts_slot_cache)
                    )
                except (ValueError, TypeError, KeyError) as exc:
                    malformed_rows += 1
                    logger.warning(
                        "Skipping malformed row at %s:%d (%s)", kpi_path, row_num, exc
                    )
                    continue

                if slot_idx > watermark_slot:
                    watermark_slot = slot_idx
                    wm_broadcasts += 1
                    for q in in_queues:
                        _put_with_worker_guard(q, ("WM", watermark_slot), workers)
                else:
                    lag = watermark_slot - slot_idx
                    if lag > 0:
                        late_rows_count += 1
                        if lag > max_lag_slots:
                            max_lag_slots = lag

                _put_with_worker_guard(
                    in_queues[partition_for_cell(cid)],
                    ("ROW", cid, slot_idx, seq, dl, prb_raw, rrc, drops, attempts, avail),
                    workers,
                )

        for q in in_queues:
            _put_with_worker_guard(q, ("EOF", None), workers)

        worker_outputs = _collect_worker_outputs(out_queue, workers)
    except Exception:
        _terminate_workers(workers)
        raise

    global_vendor_max_prb: Dict[str, float] = {}
    cell_slots: Dict[str, Dict[int, tuple]] = {}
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
        cell_slots.update(wout["cell_slots"])
        cell_results.update(wout["cell_results"])

    base_diag = {
        "mode": "initial_stream",
        "rows_read": rows_read,
        "malformed_rows": malformed_rows,
        "late_rows_seen": late_rows_count,
        "max_lateness_slots": max_lag_slots,
        "max_lateness_min": max_lag_slots * 5,
        "watermark_broadcasts": wm_broadcasts,
        "workers": worker_stats,
    }

    # Initial pass preserves pre-change baseline A1..A5 (R5 = 2 consecutive slots)
    state = _assemble_console_state(
        cells=cells,
        maint_windows=maint_windows,
        cell_results=cell_results,
        global_vendor_max_prb=global_vendor_max_prb,
        min_down_slots=2,
        elapsed_sec=time.perf_counter() - t0,
        base_diag=base_diag,
    )

    save_checkpoint(
        checkpoint_path=checkpoint_path,
        cells=cells,
        maint_windows=maint_windows,
        vendor_max_prb=global_vendor_max_prb,
        baseline_answers=state["answers"],
        cell_slots=cell_slots,
        cell_results=cell_results,
        base_diag=base_diag,
    )

    with open(answers_path, "w", encoding="utf-8") as fh:
        fh.write(_format_answers_json(state["answers"]))

    return state


def run_late_update(
    late_path: str,
    checkpoint_path: str = DEFAULT_CHECKPOINT_PATH,
    answers_path: str = "answers.json",
) -> dict:
    """Load checkpoint, apply late rows (despite R2, obeying R1), recompute only affected cells, apply 3-slot R5."""
    if not os.path.isfile(checkpoint_path):
        raise FileNotFoundError(
            f"Checkpoint not found at {checkpoint_path}. Run initial pass once first to build it."
        )

    t0 = time.perf_counter()
    with open(checkpoint_path, "rb") as fh:
        ckpt = pickle.load(fh)

    cells: Dict[str, dict] = ckpt["cells"]
    maint_windows: List[dict] = ckpt["maintenance_windows"]
    vendor_max_prb: Dict[str, float] = dict(ckpt["vendor_max_prb"])
    baseline_answers: dict = dict(ckpt["baseline_answers"])
    cell_slots: Dict[str, Dict[int, tuple]] = ckpt["cell_slots"]
    cell_results: Dict[str, dict] = ckpt["cell_results"]
    base_diag: dict = dict(ckpt["base_diag"])

    late_rows_read = 0
    malformed_rows = 0
    gaps_filled = 0
    readings_replaced = 0
    skipped_older_seq = 0
    affected_cells = set()
    ts_slot_cache: Dict[str, int] = {}

    with open(late_path, "r", newline="", encoding="utf-8") as fh:
        for row_num, row in enumerate(csv.DictReader(fh), start=2):
            late_rows_read += 1
            try:
                cid, slot_idx, seq, dl, prb_raw, rrc, drops, attempts, avail = (
                    _parse_kpi_row(row, cells, ts_slot_cache)
                )
            except (ValueError, TypeError, KeyError) as exc:
                malformed_rows += 1
                logger.warning(
                    "Skipping malformed row at %s:%d (%s)", late_path, row_num, exc
                )
                continue

            if prb_raw is not None:
                v = cells[cid]["vendor"]
                if v not in vendor_max_prb or prb_raw > vendor_max_prb[v]:
                    vendor_max_prb[v] = prb_raw

            candidate = SlotReading(
                slot_idx=slot_idx,
                ingest_seq=seq,
                dl_bytes_total=dl,
                prb_raw=prb_raw,
                rrc_conn=rrc,
                drop_calls=drops,
                call_attempts=attempts,
                avail_sec=avail,
            )

            existing_tuple = cell_slots[cid].get(slot_idx)
            if existing_tuple is None:
                cell_slots[cid][slot_idx] = (
                    candidate.ingest_seq,
                    candidate.dl_bytes_total,
                    candidate.prb_raw,
                    candidate.rrc_conn,
                    candidate.drop_calls,
                    candidate.call_attempts,
                    candidate.avail_sec,
                )
                gaps_filled += 1
                affected_cells.add(cid)
            else:
                existing = SlotReading(
                    slot_idx=slot_idx,
                    ingest_seq=existing_tuple[0],
                    dl_bytes_total=existing_tuple[1],
                    prb_raw=existing_tuple[2],
                    rrc_conn=existing_tuple[3],
                    drop_calls=existing_tuple[4],
                    call_attempts=existing_tuple[5],
                    avail_sec=existing_tuple[6],
                )
                winner, _ = rule_r1_deduplicate(existing, candidate)
                if winner is candidate:
                    cell_slots[cid][slot_idx] = (
                        candidate.ingest_seq,
                        candidate.dl_bytes_total,
                        candidate.prb_raw,
                        candidate.rrc_conn,
                        candidate.drop_calls,
                        candidate.call_attempts,
                        candidate.avail_sec,
                    )
                    readings_replaced += 1
                    affected_cells.add(cid)
                else:
                    skipped_older_seq += 1

    # Recompute traffic & KPIs ONLY for affected cells
    for cid in sorted(affected_cells):
        prev_dups = cell_results[cid]["duplicates_dropped"]
        cell_results[cid] = _recompute_cell_from_slots(
            cell_slots[cid], prev_duplicates_dropped=prev_dups
        )

    save_checkpoint(
        checkpoint_path=checkpoint_path,
        cells=cells,
        maint_windows=maint_windows,
        vendor_max_prb=vendor_max_prb,
        baseline_answers=baseline_answers,
        cell_slots=cell_slots,
        cell_results=cell_results,
        base_diag=base_diag,
    )

    late_diag = {
        "late_file": late_path,
        "late_rows_read": late_rows_read,
        "malformed_rows": malformed_rows,
        "gaps_filled": gaps_filled,
        "readings_replaced": readings_replaced,
        "skipped_older_seq": skipped_older_seq,
        "affected_cells_recomputed": len(affected_cells),
        "total_cells": len(cells),
    }

    state = _assemble_console_state(
        cells=cells,
        maint_windows=maint_windows,
        cell_results=cell_results,
        global_vendor_max_prb=vendor_max_prb,
        min_down_slots=MIN_CONSECUTIVE_DOWN_SLOTS,
        elapsed_sec=time.perf_counter() - t0,
        base_diag={**base_diag, "mode": "checkpoint_plus_late"},
        baseline_answers=baseline_answers,
        late_diag=late_diag,
    )

    with open(answers_path, "w", encoding="utf-8") as fh:
        fh.write(_format_answers_json(state["answers"]))

    return state


def print_diagnostics(state: dict) -> None:
    """Print clear pipeline diagnostics and headline answers to stdout."""
    ans = state["answers"]
    diag = state["diagnostics"]
    print("=== Night Shift Handover Pipeline Diagnostics ===")
    print(f"Handover Ref      : {ans['handover_ref']}")
    print(f"Mode              : {diag.get('mode', 'initial_stream')}")
    print(f"Elapsed           : {diag['elapsed_sec']:.2f}s")
    if "late_update" in diag:
        ld = diag["late_update"]
        print(f"Late file         : {ld['late_file']} (checkpoint loaded; kpi_5min.csv NOT opened)")
        print(
            f"Late rows merged  : {ld['late_rows_read']} read | "
            f"{ld['gaps_filled']} filled gaps, {ld['readings_replaced']} replaced readings, "
            f"{ld['skipped_older_seq']} older seq ignored, {ld.get('malformed_rows', 0)} malformed skipped"
        )
        print(
            f"Cells recomputed  : {ld['affected_cells_recomputed']} / {ld['total_cells']} affected cells"
        )
        print(f"Preserved A1..A5  : A1={ans['A1']}, A2={ans['A2']:.2f}, A3={ans['A3']}, A4={ans['A4']:.2f}, A5={ans['A5']}")
        print(f"Post-change Traffic: A6 = {ans['A6']:.2f} GB")
        print(
            f"Post-change R5 (3+): {diag['planned_incidents']} planned, "
            f"{diag['unplanned_incidents']} unplanned -> A7 = {ans['A7']}"
        )
        print(f"Post-change PRB   : {diag['post_mean_prb_pct']:.2f}%")
    else:
        print(f"Rows read (stream): {diag['rows_read']} (malformed skipped: {diag.get('malformed_rows', 0)})")
        print(f"Duplicates (R1)   : {diag['duplicates_dropped_r1']} dropped -> A1 = {ans['A1']}")
        print(
            f"Late arrivals (R2): {diag['late_rows_seen']} rows, "
            f"max lag = {diag['max_lateness_slots']} slots ({diag['max_lateness_min']} min <= 120 min)"
        )
        print(f"Counter restarts  : {diag['counter_restarts_r3']} -> A2 = {ans['A2']:.2f} GB")
        print(
            f"Incidents (R5/R6) : {diag['planned_incidents']} planned, "
            f"{diag['unplanned_incidents']} unplanned -> A3 = {ans['A3']}"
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
