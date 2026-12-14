"""Streaming 4-worker pipeline with SQLite checkpoint and incremental late updates."""

from __future__ import annotations

import csv
import json
import logging
import math
import multiprocessing as mp
import os
import queue
import shutil
import time
import zlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from rules import (
    BYTES_PER_GB,
    MIN_CONSECUTIVE_DOWN_SLOTS,
    SLOT_SECONDS,
    TOTAL_SLOTS,
    SlotReading,
    detect_cell_possible_sleeping_runs,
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
)
from storage import (
    LazyCellSeriesMap,
    init_checkpoint_db,
    init_shard_db,
    iter_cell_slot_arrays,
    load_cell_stats_from_db,
    load_cells_from_db,
    load_maintenance_from_db,
    open_db,
    read_meta,
    write_cells_and_maintenance,
    write_meta,
)

HANDOVER_REF = "NOC-8062"
NUM_WORKERS = 4
QUEUE_MAXSIZE = 512
SHARD_BATCH_SIZE = 1000
DEFAULT_CHECKPOINT_PATH = "checkpoint.db"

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
    """Validate and parse a raw CSV KPI row into a typed tuple."""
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
    """Per-cell streaming state keeping only unfinalised slots and counters in RAM."""

    __slots__ = (
        "meta",
        "pending",
        "prev_dl_bytes",
        "clean_readings",
        "duplicates_dropped",
        "total_bytes",
        "restarts",
        "vendor_prb_sum_raw",
        "vendor_prb_cnt",
        "down_slots",
    )

    def __init__(self, meta: dict) -> None:
        self.meta = meta
        self.pending: Dict[int, SlotReading] = {}
        self.prev_dl_bytes: Optional[int] = None
        self.clean_readings = 0
        self.duplicates_dropped = 0
        self.total_bytes = 0
        self.restarts = 0
        self.vendor_prb_sum_raw = 0.0
        self.vendor_prb_cnt = 0
        self.down_slots: List[int] = []

    def ingest(self, reading: SlotReading) -> None:
        existing = self.pending.get(reading.slot_idx)
        winner, had_dup = rule_r1_deduplicate(existing, reading)
        self.pending[reading.slot_idx] = winner
        if had_dup:
            self.duplicates_dropped += 1

    def finalise_up_to(
        self,
        watermark_slot: Optional[int],
        out_rows: Optional[List[tuple]] = None,
    ) -> int:
        """Finalise buffered slots past 2h lag and append DB tuples to out_rows."""
        if not self.pending:
            return 0
        if watermark_slot is None:
            ready_slots = sorted(self.pending.keys())
        else:
            ready_slots = sorted(
                s for s in self.pending.keys() if rule_r2_is_slot_finalisable(s, watermark_slot)
            )
        cid = self.meta["cell_id"]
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

            if out_rows is not None:
                out_rows.append(
                    (
                        cid,
                        s,
                        reading.ingest_seq,
                        reading.dl_bytes_total,
                        reading.prb_raw,
                        reading.rrc_conn,
                        reading.drop_calls,
                        reading.call_attempts,
                        reading.avail_sec,
                        traffic,
                    )
                )
            finalised += 1
        return finalised


def _recompute_cell_in_db(
    conn,
    cell_id: str,
    prev_duplicates_dropped: int = 0,
) -> dict:
    """Recompute traffic_bytes in SQLite and aggregate cell_stats for one cell."""
    rows = conn.execute(
        """
        SELECT slot_idx, dl_bytes_total, prb_raw, avail_sec
        FROM readings
        WHERE cell_id = ?
        ORDER BY slot_idx
        """,
        (cell_id,),
    ).fetchall()

    prev_dl: Optional[int] = None
    clean_readings = 0
    total_bytes = 0
    restarts = 0
    prb_sum_raw = 0.0
    prb_cnt = 0
    updates: List[Tuple[int, str, int]] = []

    for s, dl, prb_raw, _avail in rows:
        clean_readings += 1
        traffic, restarted = rule_r3_traffic_bytes(prev_dl, dl)
        prev_dl = dl
        total_bytes += traffic
        if restarted:
            restarts += 1
        if prb_raw is not None:
            prb_sum_raw += prb_raw
            prb_cnt += 1
        updates.append((traffic, cell_id, s))

    conn.executemany(
        "UPDATE readings SET traffic_bytes = ? WHERE cell_id = ? AND slot_idx = ?",
        updates,
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO cell_stats (
            cell_id, clean_readings, duplicates_dropped,
            total_bytes, restarts, prb_sum_raw, prb_cnt
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cell_id,
            clean_readings,
            prev_duplicates_dropped,
            total_bytes,
            restarts,
            prb_sum_raw,
            prb_cnt,
        ),
    )
    return {
        "clean_readings": clean_readings,
        "duplicates_dropped": prev_duplicates_dropped,
        "total_bytes": total_bytes,
        "restarts": restarts,
        "prb_sum_raw": prb_sum_raw,
        "prb_cnt": prb_cnt,
    }


def _flush_shard_batch(conn, batch: List[tuple]) -> None:
    """Flush a batch of finalised slot readings into a worker's SQLite shard."""
    if not batch:
        return
    conn.executemany(
        """
        INSERT OR REPLACE INTO readings (
            cell_id, slot_idx, ingest_seq, dl_bytes_total, prb_raw,
            rrc_conn, drop_calls, call_attempts, avail_sec, traffic_bytes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        batch,
    )
    conn.commit()
    batch.clear()


def _worker_main(
    worker_id: int,
    assigned_cells: Dict[str, dict],
    in_queue: mp.Queue,
    out_queue: mp.Queue,
    shard_path: str,
) -> None:
    """Worker process streaming partitioned rows into a SQLite shard after 2h lag."""
    shard_conn = None
    try:
        shard_conn = init_shard_db(shard_path)
        accumulators: Dict[str, _CellAccumulator] = {
            cid: _CellAccumulator(meta) for cid, meta in assigned_cells.items()
        }
        vendor_max_prb: Dict[str, float] = {}
        rows_processed = 0
        finalised_slots_count = 0
        watermark_flushes = 0
        batch: List[tuple] = []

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
                    finalised_slots_count += acc.finalise_up_to(wm_slot, batch)
                if len(batch) >= SHARD_BATCH_SIZE:
                    _flush_shard_batch(shard_conn, batch)
            elif tag == "EOF":
                for acc in accumulators.values():
                    finalised_slots_count += acc.finalise_up_to(None, batch)
                _flush_shard_batch(shard_conn, batch)
                break

        shard_conn.close()
        shard_conn = None

        cell_stats: Dict[str, dict] = {}
        for cid, acc in accumulators.items():
            cell_stats[cid] = {
                "clean_readings": acc.clean_readings,
                "duplicates_dropped": acc.duplicates_dropped,
                "total_bytes": acc.total_bytes,
                "restarts": acc.restarts,
                "prb_sum_raw": acc.vendor_prb_sum_raw,
                "prb_cnt": acc.vendor_prb_cnt,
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
                    "cell_stats": cell_stats,
                },
            )
        )
    except BaseException as exc:
        if shard_conn is not None:
            try:
                shard_conn.close()
            except Exception:
                pass
        try:
            out_queue.put(("ERR", worker_id, f"{type(exc).__name__}: {exc}"))
        except Exception:
            pass
        raise


def _terminate_workers(workers: List[mp.Process]) -> None:
    """Terminate and join any remaining live worker processes."""
    for w in workers:
        if w.is_alive():
            w.terminate()
    for w in workers:
        w.join(timeout=2.0)


def _ensure_workers_alive(workers: List[mp.Process]) -> None:
    """Raise a clear RuntimeError if any worker has crashed."""
    for w in workers:
        if not w.is_alive() and w.exitcode not in (None, 0):
            raise RuntimeError(
                f"Worker {w.name} crashed unexpectedly (exitcode={w.exitcode})"
            )


def _put_with_worker_guard(
    q: mp.Queue,
    item: tuple,
    workers: List[mp.Process],
) -> None:
    """Put item on a bounded queue without hanging if a worker crashes."""
    while True:
        _ensure_workers_alive(workers)
        try:
            q.put(item, timeout=0.25)
            return
        except queue.Full:
            continue


def _collect_worker_outputs(
    out_queue: mp.Queue,
    workers: List[mp.Process],
) -> List[dict]:
    """Collect results from all workers, failing fast if any worker crashes."""
    results: List[dict] = []
    expected = len(workers)
    while len(results) < expected:
        try:
            msg = out_queue.get(timeout=0.25)
        except queue.Empty:
            _ensure_workers_alive(workers)
            dead_done = [
                w for w in workers if not w.is_alive() and w.exitcode == 0
            ]
            if len(dead_done) == expected and out_queue.empty():
                raise RuntimeError("Workers exited without returning results")
            continue

        tag = msg[0]
        if tag == "ERR":
            _, wid, err_msg = msg
            _terminate_workers(workers)
            raise RuntimeError(f"Worker {wid} crashed: {err_msg}")
        if tag == "OK":
            results.append(msg[1])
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


def _assemble_console_state_from_db(
    conn,
    checkpoint_path: str,
    cells: Dict[str, dict],
    maint_windows: List[dict],
    cell_stats: Dict[str, dict],
    global_vendor_max_prb: Dict[str, float],
    min_down_slots: int,
    elapsed_sec: float,
    base_diag: dict,
    baseline_answers: Optional[dict] = None,
    late_diag: Optional[dict] = None,
    include_possible_sleeping: bool = False,
) -> dict:
    """Compute aggregates, incidents (R5/R6), sleeping cells, and timeline from SQLite."""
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

    for cid, meta in cells.items():
        cstat = cell_stats[cid]
        v = meta["vendor"]
        scale = vendor_scales.get(v, 1.0)
        clean_readings += cstat["clean_readings"]
        total_duplicates += cstat["duplicates_dropped"]
        total_bytes += cstat["total_bytes"]
        total_restarts += cstat["restarts"]
        scaled_sum = cstat["prb_sum_raw"] * scale
        prb_sum_pct += scaled_sum
        prb_cnt += cstat["prb_cnt"]
        vendor_prb_agg[v][0] += scaled_sum
        vendor_prb_agg[v][1] += cstat["prb_cnt"]

    post_total_gb = round(total_bytes / BYTES_PER_GB, 2)
    post_mean_prb = round(prb_sum_pct / prb_cnt, 2) if prb_cnt else 0.0

    # Query only down slots (avail_sec == 0) for R5
    down_by_cell: Dict[str, List[int]] = defaultdict(list)
    for cid, s in conn.execute(
        "SELECT cell_id, slot_idx FROM readings WHERE avail_sec = 0 ORDER BY cell_id, slot_idx"
    ):
        down_by_cell[cid].append(s)

    all_cell_runs: List[Tuple[str, str, int, int]] = []
    for cid, meta in cells.items():
        down_runs = rule_r5_cell_down_runs(
            down_by_cell.get(cid, []), min_consecutive=min_down_slots
        )
        for start_s, end_s in down_runs:
            all_cell_runs.append((meta["site_id"], cid, start_s, end_s))

    # Stream readings one cell at a time from SQLite for sleeping detection & timeline states
    raw_sleeping_runs: List[dict] = []
    raw_possible_runs: List[dict] = []
    avail_arrays_by_cell: Dict[str, List[Optional[int]]] = {}
    for cid, slot_traffic, slot_avail, slot_rrc in iter_cell_slot_arrays(conn):
        meta = cells[cid]
        avail_arrays_by_cell[cid] = slot_avail
        sleep_hits = detect_cell_sleeping_runs(
            slot_traffic, slot_avail, slot_rrc, meta["decomm_slot"]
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
        if include_possible_sleeping:
            poss_hits = detect_cell_possible_sleeping_runs(
                slot_traffic, slot_avail, slot_rrc, meta["decomm_slot"]
            )
            for hit in poss_hits:
                raw_possible_runs.append(
                    {
                        "cell_id": cid,
                        "site_id": meta["site_id"],
                        "cluster": meta["cluster"],
                        "vendor": meta["vendor"],
                        "band_mhz": meta["band_mhz"],
                        **hit,
                    }
                )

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

    possible_sleeping_suspects: List[dict] = []
    for hit in sorted(raw_possible_runs, key=lambda x: (-x["duration_slots"], x["cell_id"])):
        cid = hit["cell_id"]
        if cid in sleep_windows_by_cell:
            continue
        start_slot = hit["start_slot"]
        end_slot = hit["end_slot"]
        duration_slots = hit["duration_slots"]
        d1_med_mb = round(hit["day1_median_bytes"] / 1_000_000, 1)
        d2_mean_mb = round(hit["day2_mean_bytes"] / 1_000_000, 2)
        drop_pct = round((1.0 - hit["drop_ratio"]) * 100, 1)
        possible_sleeping_suspects.append(
            {
                "id": f"PSLP-{cid}-{start_slot}",
                "kind": "possible_sleeping",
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
                "drop_pct": drop_pct,
                "severity_score": 15000 + duration_slots * 25 + int(drop_pct),
                "reason": (
                    f"Possible sharp drop (-{drop_pct:.1f}%): {d2_mean_mb:.2f} MB/slot "
                    f"vs {d1_med_mb:.1f} MB/slot Day 1 baseline"
                ),
            }
        )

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
    empty_avail: List[Optional[int]] = [None] * TOTAL_SLOTS

    for cid in sorted(cells.keys(), key=lambda c: (cells[c]["site_id"], c)):
        meta = cells[cid]
        cstat = cell_stats[cid]
        scale = vendor_scales.get(meta["vendor"], 1.0)
        mean_prb = (
            round((cstat["prb_sum_raw"] * scale) / cstat["prb_cnt"], 2)
            if cstat["prb_cnt"]
            else 0.0
        )
        traf_gb = round(cstat["total_bytes"] / BYTES_PER_GB, 2)
        is_sleeping = cid in sleep_windows_by_cell
        has_incident = cell_incident_counts[cid] > 0
        has_unplanned = cell_unplanned_counts[cid] > 0
        is_decomm = meta["decomm_slot"] is not None
        is_problem = is_sleeping or has_incident

        slot_avail = avail_arrays_by_cell.pop(cid, empty_avail)
        states = _build_cell_timeline_states(
            meta, slot_avail, sleep_windows_by_cell.get(cid, [])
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
        "possible_sleeping_count": len(possible_sleeping_suspects),
        "include_possible_sleeping": include_possible_sleeping,
        "decommissioned_cells": sum(1 for c in cells.values() if c["decomm_slot"] is not None),
        "vendor_prb": vendor_diag,
        "storage": "sqlite",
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
        "possible_sleeping_suspects": possible_sleeping_suspects,
        "timeline": timeline_rows,
        "cell_series": LazyCellSeriesMap(checkpoint_path, cells, vendor_scales),
    }


def run_pipeline(
    data_dir: str = "given_data",
    answers_path: str = "answers.json",
    checkpoint_path: str = DEFAULT_CHECKPOINT_PATH,
    worker_fn=_worker_main,
    include_possible_sleeping: bool = False,
) -> dict:
    """Execute initial streaming pipeline, write SQLite checkpoint, write answers.json."""
    t0 = time.perf_counter()

    cells_path = os.path.join(data_dir, "cells.csv")
    maint_path = os.path.join(data_dir, "maintenance.csv")
    kpi_path = os.path.join(data_dir, "kpi_5min.csv")

    cells = load_cells(cells_path)
    maint_windows = load_maintenance(maint_path)

    partitioned_cells: List[Dict[str, dict]] = [{} for _ in range(NUM_WORKERS)]
    for cid, meta in cells.items():
        partitioned_cells[partition_for_cell(cid)][cid] = meta

    shard_paths = [f"{checkpoint_path}.shard-{wid}.db" for wid in range(NUM_WORKERS)]
    ctx = mp.get_context("spawn")
    in_queues = [ctx.Queue(maxsize=QUEUE_MAXSIZE) for _ in range(NUM_WORKERS)]
    out_queue = ctx.Queue()

    workers = [
        ctx.Process(
            target=worker_fn,
            args=(wid, partitioned_cells[wid], in_queues[wid], out_queue, shard_paths[wid]),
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
        for w in workers:
            w.join()
    except Exception:
        _terminate_workers(workers)
        for sp in shard_paths:
            if os.path.exists(sp):
                os.remove(sp)
        raise

    global_vendor_max_prb: Dict[str, float] = {}
    cell_stats: Dict[str, dict] = {}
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
        cell_stats.update(wout["cell_stats"])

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

    tmp_db = f"{checkpoint_path}.tmp"
    conn = init_checkpoint_db(tmp_db)
    try:
        write_cells_and_maintenance(conn, cells, maint_windows)
        conn.executemany(
            """
            INSERT INTO cell_stats (
                cell_id, clean_readings, duplicates_dropped,
                total_bytes, restarts, prb_sum_raw, prb_cnt
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    cid,
                    cs["clean_readings"],
                    cs["duplicates_dropped"],
                    cs["total_bytes"],
                    cs["restarts"],
                    cs["prb_sum_raw"],
                    cs["prb_cnt"],
                )
                for cid, cs in cell_stats.items()
            ],
        )
        conn.commit()

        for sp in shard_paths:
            conn.execute("ATTACH DATABASE ? AS shard", (sp,))
            conn.execute("INSERT INTO readings SELECT * FROM shard.readings")
            conn.commit()
            conn.execute("DETACH DATABASE shard")
            os.remove(sp)

        state = _assemble_console_state_from_db(
            conn=conn,
            checkpoint_path=checkpoint_path,
            cells=cells,
            maint_windows=maint_windows,
            cell_stats=cell_stats,
            global_vendor_max_prb=global_vendor_max_prb,
            min_down_slots=2,
            elapsed_sec=time.perf_counter() - t0,
            base_diag=base_diag,
            include_possible_sleeping=include_possible_sleeping,
        )
        write_meta(conn, "vendor_max_prb", global_vendor_max_prb)
        write_meta(conn, "baseline_answers", state["answers"])
        write_meta(conn, "base_diag", base_diag)
        conn.commit()
    finally:
        conn.close()

    os.replace(tmp_db, checkpoint_path)

    with open(answers_path, "w", encoding="utf-8") as fh:
        fh.write(_format_answers_json(state["answers"]))

    return state


def apply_rows_to_checkpoint(
    raw_rows,
    source_label: str,
    checkpoint_path: str = DEFAULT_CHECKPOINT_PATH,
    answers_path: Optional[str] = "answers.json",
    include_possible_sleeping: bool = False,
    mode_label: str = "checkpoint_plus_late",
) -> dict:
    """Apply an iterable of CSV dict rows onto SQLite checkpoint and recompute affected cells."""
    if not os.path.isfile(checkpoint_path):
        raise FileNotFoundError(
            f"Checkpoint not found at {checkpoint_path}. Run initial pass once first to build it."
        )

    t0 = time.perf_counter()
    tmp_db = f"{checkpoint_path}.tmp"
    shutil.copy2(checkpoint_path, tmp_db)
    conn = open_db(tmp_db)

    try:
        cells = load_cells_from_db(conn)
        maint_windows = load_maintenance_from_db(conn)
        cell_stats = load_cell_stats_from_db(conn)
        vendor_max_prb: Dict[str, float] = read_meta(conn, "vendor_max_prb")
        baseline_answers: dict = read_meta(conn, "baseline_answers")
        base_diag: dict = read_meta(conn, "base_diag")

        late_rows_read = 0
        malformed_rows = 0
        gaps_filled = 0
        readings_replaced = 0
        skipped_older_seq = 0
        affected_cells = set()
        ts_slot_cache: Dict[str, int] = {}

        for row_num, row in enumerate(raw_rows, start=2):
            late_rows_read += 1
            try:
                cid, slot_idx, seq, dl, prb_raw, rrc, drops, attempts, avail = (
                    _parse_kpi_row(row, cells, ts_slot_cache)
                )
            except (ValueError, TypeError, KeyError) as exc:
                malformed_rows += 1
                logger.warning(
                    "Skipping malformed row at %s:%d (%s)", source_label, row_num, exc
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

            existing_row = conn.execute(
                """
                SELECT ingest_seq, dl_bytes_total, prb_raw,
                       rrc_conn, drop_calls, call_attempts, avail_sec
                FROM readings
                WHERE cell_id = ? AND slot_idx = ?
                """,
                (cid, slot_idx),
            ).fetchone()

            if existing_row is None:
                conn.execute(
                    """
                    INSERT INTO readings (
                        cell_id, slot_idx, ingest_seq, dl_bytes_total, prb_raw,
                        rrc_conn, drop_calls, call_attempts, avail_sec, traffic_bytes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (cid, slot_idx, seq, dl, prb_raw, rrc, drops, attempts, avail),
                )
                gaps_filled += 1
                affected_cells.add(cid)
            else:
                existing = SlotReading(
                    slot_idx=slot_idx,
                    ingest_seq=existing_row[0],
                    dl_bytes_total=existing_row[1],
                    prb_raw=existing_row[2],
                    rrc_conn=existing_row[3],
                    drop_calls=existing_row[4],
                    call_attempts=existing_row[5],
                    avail_sec=existing_row[6],
                )
                winner, _ = rule_r1_deduplicate(existing, candidate)
                if winner is candidate:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO readings (
                            cell_id, slot_idx, ingest_seq, dl_bytes_total, prb_raw,
                            rrc_conn, drop_calls, call_attempts, avail_sec, traffic_bytes
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                        """,
                        (cid, slot_idx, seq, dl, prb_raw, rrc, drops, attempts, avail),
                    )
                    readings_replaced += 1
                    affected_cells.add(cid)
                else:
                    skipped_older_seq += 1

        # Recompute traffic & KPIs ONLY for affected cells
        for cid in sorted(affected_cells):
            prev_dups = cell_stats[cid]["duplicates_dropped"]
            cell_stats[cid] = _recompute_cell_in_db(
                conn, cid, prev_duplicates_dropped=prev_dups
            )

        write_meta(conn, "vendor_max_prb", vendor_max_prb)
        conn.commit()

        late_diag = {
            "late_file": source_label,
            "late_rows_read": late_rows_read,
            "malformed_rows": malformed_rows,
            "gaps_filled": gaps_filled,
            "readings_replaced": readings_replaced,
            "skipped_older_seq": skipped_older_seq,
            "affected_cells_recomputed": len(affected_cells),
            "total_cells": len(cells),
        }

        state = _assemble_console_state_from_db(
            conn=conn,
            checkpoint_path=checkpoint_path,
            cells=cells,
            maint_windows=maint_windows,
            cell_stats=cell_stats,
            global_vendor_max_prb=vendor_max_prb,
            min_down_slots=MIN_CONSECUTIVE_DOWN_SLOTS,
            elapsed_sec=time.perf_counter() - t0,
            base_diag={**base_diag, "mode": mode_label},
            baseline_answers=baseline_answers,
            late_diag=late_diag,
            include_possible_sleeping=include_possible_sleeping,
        )
    finally:
        conn.close()

    os.replace(tmp_db, checkpoint_path)

    if answers_path is not None:
        with open(answers_path, "w", encoding="utf-8") as fh:
            fh.write(_format_answers_json(state["answers"]))

    return state


def run_late_update(
    late_path: str,
    checkpoint_path: str = DEFAULT_CHECKPOINT_PATH,
    answers_path: Optional[str] = "answers.json",
    include_possible_sleeping: bool = False,
) -> dict:
    """Load SQLite checkpoint, apply late rows, recompute only affected cells, apply 3-slot R5."""
    with open(late_path, "r", newline="", encoding="utf-8") as fh:
        return apply_rows_to_checkpoint(
            raw_rows=csv.DictReader(fh),
            source_label=late_path,
            checkpoint_path=checkpoint_path,
            answers_path=answers_path,
            include_possible_sleeping=include_possible_sleeping,
            mode_label="checkpoint_plus_late",
        )


class LiveFileFollower:
    """Tails newly appended CSV lines on a file and incrementally updates the checkpoint."""

    def __init__(
        self,
        watch_path: str,
        checkpoint_path: str = DEFAULT_CHECKPOINT_PATH,
        include_possible_sleeping: bool = False,
        start_at_end: bool = False,
    ) -> None:
        self.watch_path = watch_path
        self.checkpoint_path = checkpoint_path
        self.include_possible_sleeping = include_possible_sleeping
        self.header: Optional[str] = None
        self.offset = 0
        if start_at_end and os.path.isfile(watch_path):
            with open(watch_path, "rb") as fh:
                first_line = fh.readline()
                if first_line.endswith(b"\n"):
                    self.header = first_line.decode("utf-8").rstrip("\r\n")
                fh.seek(0, os.SEEK_END)
                self.offset = fh.tell()

    def poll_once(self) -> Optional[dict]:
        """Read any newly appended complete lines and return updated state, or None."""
        if not os.path.isfile(self.watch_path):
            return None

        with open(self.watch_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size < self.offset:
                # File rotated/truncated
                self.offset = 0
                self.header = None
            if size == self.offset:
                return None

            fh.seek(self.offset)
            chunk = fh.read()
            last_nl = chunk.rfind(b"\n")
            if last_nl == -1:
                return None
            complete_bytes = chunk[: last_nl + 1]
            self.offset += last_nl + 1

        text = complete_bytes.decode("utf-8", errors="replace")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if not lines:
            return None

        if self.header is None:
            self.header = lines[0]
            data_lines = lines[1:]
        else:
            data_lines = lines

        if not data_lines:
            return None

        reader = csv.DictReader([self.header, *data_lines])
        return apply_rows_to_checkpoint(
            raw_rows=reader,
            source_label=self.watch_path,
            checkpoint_path=self.checkpoint_path,
            answers_path=None,
            include_possible_sleeping=self.include_possible_sleeping,
            mode_label="live_follow",
        )


def print_diagnostics(state: dict) -> None:
    """Print clear pipeline diagnostics and headline answers to stdout."""
    ans = state["answers"]
    diag = state["diagnostics"]
    print("=== Night Shift Handover Pipeline Diagnostics ===")
    print(f"Handover Ref      : {ans['handover_ref']}")
    print(f"Mode              : {diag.get('mode', 'initial_stream')}")
    print(f"Elapsed           : {diag['elapsed_sec']:.2f}s (storage={diag.get('storage', 'sqlite')})")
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
