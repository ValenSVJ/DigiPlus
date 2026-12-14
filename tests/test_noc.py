"""Unit tests for domain rules and late-row updates using small made-up data."""

import builtins
import contextlib
import json
import os
import sqlite3
import tempfile
import unittest

from noc import ConsoleServer
from pipeline import (
    LiveFileFollower,
    _CellAccumulator,
    _recompute_cell_in_db,
    load_maintenance,
    parse_ist_ts,
    parse_utc_ts,
    run_late_update,
    run_pipeline,
)
from storage import (
    LazyCellSeriesMap,
    init_checkpoint_db,
    write_cells_and_maintenance,
    write_meta,
)
from rules import (
    DAY2_START_SLOT,
    TOTAL_SLOTS,
    SlotReading,
    detect_cell_possible_sleeping_runs,
    detect_cell_sleeping_runs,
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


def _crashing_worker(worker_id, assigned_cells, in_queue, out_queue, shard_path):
    """Top-level spawnable worker that crashes immediately for failure tests."""
    if worker_id == 0:
        raise RuntimeError("simulated worker boom")
    while True:
        msg = in_queue.get()
        if msg[0] == "EOF":
            break
    out_queue.put(
        (
            "OK",
            {
                "worker_id": worker_id,
                "rows_processed": 0,
                "finalised_slots": 0,
                "watermark_flushes": 0,
                "vendor_max_prb": {},
                "cell_stats": {},
            },
        )
    )


def _create_test_sqlite_checkpoint(
    ckpt_path, cells, slot_rows, vendor_max_prb, baseline_answers
):
    """Helper to seed a minimal SQLite checkpoint DB for unit tests."""
    conn = init_checkpoint_db(ckpt_path)
    write_cells_and_maintenance(conn, cells, [])
    conn.executemany(
        """
        INSERT INTO readings (
            cell_id, slot_idx, ingest_seq, dl_bytes_total, prb_raw,
            rrc_conn, drop_calls, call_attempts, avail_sec, traffic_bytes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
        """,
        slot_rows,
    )
    for cid in cells:
        _recompute_cell_in_db(conn, cid, prev_duplicates_dropped=0)
    write_meta(conn, "vendor_max_prb", vendor_max_prb)
    write_meta(conn, "baseline_answers", baseline_answers)
    write_meta(conn, "base_diag", {"mode": "initial_stream"})
    conn.commit()
    conn.close()


class TestRulesAndPipeline(unittest.TestCase):
    def test_r1_duplicates_highest_ingest_seq_wins(self):
        r_low = SlotReading(5, 100, 1000, 10.0, 1, 0, 1, 300)
        r_high = SlotReading(5, 250, 2000, 20.0, 2, 0, 2, 300)

        winner1, had_dup1 = rule_r1_deduplicate(r_low, r_high)
        winner2, had_dup2 = rule_r1_deduplicate(r_high, r_low)

        self.assertEqual(winner1.ingest_seq, 250)
        self.assertEqual(winner2.ingest_seq, 250)
        self.assertTrue(had_dup1 and had_dup2)

    def test_r3_first_reading_and_counter_restarts(self):
        self.assertEqual(rule_r3_traffic_bytes(None, 9999), (0, False))
        self.assertEqual(rule_r3_traffic_bytes(9999, 12500), (2501, False))
        self.assertEqual(rule_r3_traffic_bytes(12500, 400), (400, True))

    def test_r4_missing_rows_are_not_down(self):
        self.assertTrue(rule_r4_is_cell_down(0))
        self.assertFalse(rule_r4_is_cell_down(1))
        acc = _CellAccumulator(
            {
                "cell_id": "S1-1",
                "site_id": "S1",
                "cluster": "CL1",
                "vendor": "ALPHA",
                "band_mhz": 700,
                "status": "active",
                "decommissioned_at": None,
                "decomm_ts": None,
                "decomm_slot": None,
            }
        )
        acc.ingest(SlotReading(0, 1, 1000, None, 0, 0, 0, 0))
        acc.ingest(SlotReading(2, 2, 1500, 40.0, 1, 0, 2, 300))
        flushed = []
        acc.finalise_up_to(None, flushed)
        self.assertEqual(acc.down_slots, [0])
        self.assertEqual([row[1] for row in flushed], [0, 2])
        self.assertEqual(acc.vendor_prb_cnt, 1)
        self.assertEqual(acc.vendor_prb_sum_raw, 40.0)

    def test_r5_three_slot_incidents_and_gap_breaks(self):
        self.assertEqual(
            rule_r5_cell_down_runs([0, 1, 5, 6, 8, 10, 11, 12]),
            [(10, 12)],
        )

    def test_r5_site_merging(self):
        merged = rule_r5_merge_site_incidents(
            [
                ("S1", "S1-1", 10, 13),
                ("S1", "S1-2", 12, 15),
                ("S1", "S1-3", 15, 18),
                ("S2", "S2-1", 10, 13),
            ]
        )
        self.assertEqual(len(merged), 2)
        self.assertEqual(
            merged[0],
            {
                "site_id": "S1",
                "start_slot": 10,
                "end_slot": 18,
                "cells": ["S1-1", "S1-2", "S1-3"],
            },
        )
        self.assertEqual(merged[1]["site_id"], "S2")

    def test_r6_window_edges_and_ist_conversion(self):
        with tempfile.TemporaryDirectory() as td:
            mpath = os.path.join(td, "maintenance.csv")
            with open(mpath, "w", encoding="utf-8") as fh:
                fh.write("ticket,site_id,activity,start_ist,end_ist\n")
                fh.write("CHG-1,S1,Upgrade,2026-12-08 02:00,2026-12-08 05:00\n")

            windows = load_maintenance(mpath)
            self.assertEqual(len(windows), 1)
            win = windows[0]
            self.assertEqual(win["start_ts"], parse_utc_ts("2026-12-07T20:30:00Z"))
            self.assertEqual(win["end_ts"], parse_utc_ts("2026-12-07T23:30:00Z"))
            self.assertEqual(parse_ist_ts("2026-12-08 02:00"), win["start_ts"])

            # Exact boundary inside -> planned
            self.assertEqual(
                rule_r6_classify_incident(win["start_ts"], win["end_ts"], windows),
                (True, win),
            )
            # 1 second before start -> unplanned
            self.assertEqual(
                rule_r6_classify_incident(win["start_ts"] - 1, win["end_ts"], windows),
                (False, None),
            )
            # 1 second after end -> unplanned
            self.assertEqual(
                rule_r6_classify_incident(win["start_ts"], win["end_ts"] + 1, windows),
                (False, None),
            )

    def test_r7_prb_scaling_and_empty_exclusion(self):
        scales = rule_r7_detect_vendor_prb_scales(
            {"ALPHA": 98.5, "BRAVO": 92.1, "CHARLIE": 0.99}
        )
        self.assertEqual(scales, {"ALPHA": 1.0, "BRAVO": 1.0, "CHARLIE": 100.0})
        self.assertAlmostEqual(rule_r7_scale_prb(0.4215, scales["CHARLIE"]), 42.15)
        self.assertIsNone(rule_r7_scale_prb(None, scales["CHARLIE"]))

    def test_sleeping_cells_strict_vs_quiet_every_day(self):
        traffic = [None] * TOTAL_SLOTS
        avail = [None] * TOTAL_SLOTS
        rrc = [None] * TOTAL_SLOTS

        # Quiet every day cell -> must NOT be flagged
        for i in range(12):
            traffic[10 + i] = 100_000
            avail[10 + i] = 300
            rrc[10 + i] = 0
            traffic[DAY2_START_SLOT + 10 + i] = 0
            avail[DAY2_START_SLOT + 10 + i] = 300
            rrc[DAY2_START_SLOT + 10 + i] = 0
        self.assertEqual(detect_cell_sleeping_runs(traffic, avail, rrc, None), [])

        # True sleeping cell: Day 1 ~100 MB/slot, Day 2 ~0 MB/slot while avail=300 for 12 slots
        for i in range(12):
            s1 = 40 + i
            s2 = DAY2_START_SLOT + s1
            traffic[s1] = 100_000_000
            avail[s1] = 300
            rrc[s1] = 25
            traffic[s2] = 0
            avail[s2] = 300
            rrc[s2] = 0
        hits = detect_cell_sleeping_runs(traffic, avail, rrc, None)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["start_slot"], DAY2_START_SLOT + 40)
        self.assertEqual(hits[0]["end_slot"], DAY2_START_SLOT + 51)

    def test_late_rows_recalculate_next_delta_and_never_open_main_feed(self):
        with tempfile.TemporaryDirectory() as td:
            cells = {
                "S1-1": {
                    "cell_id": "S1-1",
                    "site_id": "S1",
                    "cluster": "CL1",
                    "vendor": "CHARLIE",
                    "band_mhz": 700,
                    "status": "active",
                    "decommissioned_at": None,
                    "decomm_ts": None,
                    "decomm_slot": None,
                }
            }
            ckpt_path = os.path.join(td, "checkpoint.db")
            _create_test_sqlite_checkpoint(
                ckpt_path,
                cells,
                [
                    ("S1-1", 0, 10, 1000, 0.5, 1, 0, 1, 300),
                    ("S1-1", 1, 11, 5000, 0.5, 1, 0, 1, 300),
                ],
                {"CHARLIE": 0.5},
                {
                    "handover_ref": "NOC-8062",
                    "A1": 2,
                    "A2": 0.0,
                    "A3": 0,
                    "A4": 50.0,
                    "A5": "",
                },
            )
            self.assertTrue(rule_r2_is_slot_finalisable(0, 100))

            late_csv = os.path.join(td, "late.csv")
            with open(late_csv, "w", encoding="utf-8") as fh:
                fh.write(
                    "ingest_seq,ts,cell_id,dl_bytes_total,prb_util,rrc_conn,drop_calls,call_attempts,avail_sec\n"
                )
                # Replace slot 0 with higher seq=99, dl=2000 -> slot 1 diff changes 4000 -> 3000
                fh.write("99,2026-12-07T00:00:00Z,S1-1,2000,0.5,1,0,1,300\n")
                # Older seq=5 on slot 1 must lose to existing seq=11
                fh.write("5,2026-12-07T00:05:00Z,S1-1,99999,0.5,1,0,1,300\n")
                # Fill 3 consecutive down slots -> 1 incident
                fh.write("100,2026-12-07T00:10:00Z,S1-1,2000,0.0,0,0,0,0\n")
                fh.write("101,2026-12-07T00:15:00Z,S1-1,2000,0.0,0,0,0,0\n")
                fh.write("102,2026-12-07T00:20:00Z,S1-1,2000,0.0,0,0,0,0\n")

            ans_path = os.path.join(td, "answers.json")
            opened = []
            real_open = builtins.open

            def spy_open(file, *args, **kwargs):
                opened.append(str(file))
                if "kpi_5min" in str(file):
                    raise AssertionError(f"kpi_5min.csv must not be opened: {file}")
                return real_open(file, *args, **kwargs)

            builtins.open = spy_open
            try:
                state = run_late_update(
                    late_csv, checkpoint_path=ckpt_path, answers_path=ans_path
                )
            finally:
                builtins.open = real_open

            self.assertIsInstance(state["cell_series"], LazyCellSeriesMap)
            self.assertEqual(state["cell_series"]["S1-1"]["traffic_mb"][1], 0.003)
            self.assertEqual(state["diagnostics"]["storage"], "sqlite")
            self.assertEqual(state["diagnostics"]["late_update"]["gaps_filled"], 3)
            self.assertEqual(state["diagnostics"]["late_update"]["readings_replaced"], 1)
            self.assertEqual(state["diagnostics"]["late_update"]["skipped_older_seq"], 1)
            self.assertEqual(state["answers"]["A7"], 1)
            self.assertEqual(state["answers"]["A1"], 2)  # baseline A1 preserved
            self.assertFalse(any("kpi_5min" in p for p in opened))
            with open(ans_path, encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertEqual(saved["handover_ref"], "NOC-8062")

    def test_sequential_late_updates_persist_to_checkpoint(self):
        with tempfile.TemporaryDirectory() as td:
            cells = {
                "S1-1": {
                    "cell_id": "S1-1",
                    "site_id": "S1",
                    "cluster": "CL1",
                    "vendor": "ALPHA",
                    "band_mhz": 700,
                    "status": "active",
                    "decommissioned_at": None,
                    "decomm_ts": None,
                    "decomm_slot": None,
                }
            }
            ckpt_path = os.path.join(td, "checkpoint.db")
            _create_test_sqlite_checkpoint(
                ckpt_path,
                cells,
                [("S1-1", 0, 10, 1000, 10.0, 1, 0, 1, 300)],
                {"ALPHA": 10.0},
                {
                    "handover_ref": "NOC-8062",
                    "A1": 1,
                    "A2": 0.0,
                    "A3": 0,
                    "A4": 10.0,
                    "A5": "",
                },
            )

            late1 = os.path.join(td, "late1.csv")
            with open(late1, "w", encoding="utf-8") as fh:
                fh.write("ingest_seq,ts,cell_id,dl_bytes_total,prb_util,rrc_conn,drop_calls,call_attempts,avail_sec\n")
                fh.write("20,2026-12-07T00:05:00Z,S1-1,2000,10.0,1,0,1,0\n")
                fh.write("21,2026-12-07T00:10:00Z,S1-1,2000,10.0,1,0,1,0\n")

            late2 = os.path.join(td, "late2.csv")
            with open(late2, "w", encoding="utf-8") as fh:
                fh.write("ingest_seq,ts,cell_id,dl_bytes_total,prb_util,rrc_conn,drop_calls,call_attempts,avail_sec\n")
                # 3rd consecutive down slot builds on late1's slots 1 & 2!
                fh.write("22,2026-12-07T00:15:00Z,S1-1,5000,10.0,1,0,1,0\n")
                # Older seq=15 on slot 1 must NOT overwrite late1's seq=20!
                fh.write("15,2026-12-07T00:05:00Z,S1-1,9999,10.0,1,0,1,300\n")

            ans_path = os.path.join(td, "answers.json")
            st1 = run_late_update(late1, checkpoint_path=ckpt_path, answers_path=ans_path)
            self.assertEqual(st1["answers"]["A7"], 0)
            st2 = run_late_update(late2, checkpoint_path=ckpt_path, answers_path=ans_path)
            self.assertEqual(st2["answers"]["A7"], 1)
            self.assertEqual(st2["diagnostics"]["late_update"]["skipped_older_seq"], 1)
            self.assertEqual(st2["answers"]["A1"], 1)

    def test_malformed_rows_are_logged_counted_and_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "cells.csv"), "w", encoding="utf-8") as fh:
                fh.write("cell_id,site_id,cluster,vendor,band_mhz,status,decommissioned_at\n")
                fh.write("S1-1,S1,CL1,ALPHA,700,active,\n")
            with open(os.path.join(td, "maintenance.csv"), "w", encoding="utf-8") as fh:
                fh.write("ticket,site_id,activity,start_ist,end_ist\n")
            with open(os.path.join(td, "kpi_5min.csv"), "w", encoding="utf-8") as fh:
                fh.write("ingest_seq,ts,cell_id,dl_bytes_total,prb_util,rrc_conn,drop_calls,call_attempts,avail_sec\n")
                fh.write("1,2026-12-07T00:00:00Z,S1-1,1000,10.0,1,0,1,300\n")
                fh.write("2,BAD_TS,S1-1,2000,10.0,1,0,1,300\n")
                fh.write("3,2026-12-07T00:05:00Z,UNKNOWN-1,2000,10.0,1,0,1,300\n")
                fh.write("4,2026-12-07T00:05:00Z,S1-1,not_an_int,10.0,1,0,1,300\n")
                fh.write("5,2026-12-07T00:05:00Z,S1-1,2500,10.0,1,0,1,300\n")

            ckpt_path = os.path.join(td, "checkpoint.db")
            ans_path = os.path.join(td, "answers.json")
            with self.assertLogs("noc.pipeline", level="WARNING") as cm:
                st = run_pipeline(
                    data_dir=td, answers_path=ans_path, checkpoint_path=ckpt_path
                )
            self.assertEqual(st["diagnostics"]["malformed_rows"], 3)
            self.assertEqual(len(cm.output), 3)
            self.assertEqual(st["answers"]["A1"], 2)
            # Confirm processed readings were persisted into SQLite
            with contextlib.closing(sqlite3.connect(ckpt_path)) as conn:
                cnt = conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
            self.assertEqual(cnt, 2)

            late_csv = os.path.join(td, "late.csv")
            with open(late_csv, "w", encoding="utf-8") as fh:
                fh.write("ingest_seq,ts,cell_id,dl_bytes_total,prb_util,rrc_conn,drop_calls,call_attempts,avail_sec\n")
                fh.write("6,2026-12-07T00:10:00Z,S1-1,3500,10.0,1,0,1,999\n")  # avail > 300
                fh.write("7,2026-12-07T00:10:00Z,S1-1,3500,10.0,1,0,1,300\n")

            with self.assertLogs("noc.pipeline", level="WARNING") as cm2:
                st_late = run_late_update(
                    late_csv, checkpoint_path=ckpt_path, answers_path=ans_path
                )
            self.assertEqual(st_late["diagnostics"]["late_update"]["malformed_rows"], 1)
            self.assertEqual(len(cm2.output), 1)
            self.assertEqual(st_late["diagnostics"]["clean_readings"], 3)

    def test_worker_crash_raises_clear_error(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "cells.csv"), "w", encoding="utf-8") as fh:
                fh.write("cell_id,site_id,cluster,vendor,band_mhz,status,decommissioned_at\n")
                fh.write("S1-1,S1,CL1,ALPHA,700,active,\n")
            with open(os.path.join(td, "maintenance.csv"), "w", encoding="utf-8") as fh:
                fh.write("ticket,site_id,activity,start_ist,end_ist\n")
            with open(os.path.join(td, "kpi_5min.csv"), "w", encoding="utf-8") as fh:
                fh.write("ingest_seq,ts,cell_id,dl_bytes_total,prb_util,rrc_conn,drop_calls,call_attempts,avail_sec\n")
                fh.write("1,2026-12-07T00:00:00Z,S1-1,1000,10.0,1,0,1,300\n")

            with self.assertRaises(RuntimeError) as ctx:
                run_pipeline(
                    data_dir=td,
                    answers_path=os.path.join(td, "answers.json"),
                    checkpoint_path=os.path.join(td, "checkpoint.db"),
                    worker_fn=_crashing_worker,
                )
            self.assertIn("0", str(ctx.exception))
            self.assertIn("crashed", str(ctx.exception).lower())

    def test_optional_possible_sleeping_drop_off_by_default(self):
        traffic = [None] * TOTAL_SLOTS
        avail = [None] * TOTAL_SLOTS
        rrc = [None] * TOTAL_SLOTS

        # Day 1: 100 MB/slot; Day 2: sharp drop to 15 MB/slot (non-zero, 15%)
        for i in range(12):
            s1 = 60 + i
            s2 = DAY2_START_SLOT + s1
            traffic[s1] = 100_000_000
            avail[s1] = 300
            rrc[s1] = 30
            traffic[s2] = 15_000_000
            avail[s2] = 300
            rrc[s2] = 4

        # Strict check must NOT flag it
        self.assertEqual(detect_cell_sleeping_runs(traffic, avail, rrc, None), [])
        # Optional possible check flags it cleanly
        poss = detect_cell_possible_sleeping_runs(traffic, avail, rrc, None)
        self.assertEqual(len(poss), 1)
        self.assertEqual(poss[0]["start_slot"], DAY2_START_SLOT + 60)

        with tempfile.TemporaryDirectory() as td:
            cells = {
                "S1-1": {
                    "cell_id": "S1-1",
                    "site_id": "S1",
                    "cluster": "CL1",
                    "vendor": "ALPHA",
                    "band_mhz": 700,
                    "status": "active",
                    "decommissioned_at": None,
                    "decomm_ts": None,
                    "decomm_slot": None,
                }
            }
            rows = [("S1-1", 0, 1, 1000, 20.0, 1, 0, 1, 300)]
            dl = 1000
            for s in range(TOTAL_SLOTS):
                if traffic[s] is not None:
                    dl += traffic[s]
                    rows.append(("S1-1", s, s + 2, dl, 20.0, rrc[s], 0, 1, avail[s]))
            ckpt_path = os.path.join(td, "checkpoint.db")
            _create_test_sqlite_checkpoint(
                ckpt_path,
                cells,
                rows,
                {"ALPHA": 20.0},
                {
                    "handover_ref": "NOC-8062",
                    "A1": len(rows),
                    "A2": 0.0,
                    "A3": 0,
                    "A4": 20.0,
                    "A5": "",
                },
            )
            late_empty = os.path.join(td, "empty_late.csv")
            with open(late_empty, "w", encoding="utf-8") as fh:
                fh.write("ingest_seq,ts,cell_id,dl_bytes_total,prb_util,rrc_conn,drop_calls,call_attempts,avail_sec\n")
            ans_path = os.path.join(td, "answers.json")

            st_default = run_late_update(
                late_empty, checkpoint_path=ckpt_path, answers_path=ans_path
            )
            self.assertEqual(st_default["possible_sleeping_suspects"], [])
            self.assertEqual(st_default["sleeping_suspects"], [])

            st_opt = run_late_update(
                late_empty,
                checkpoint_path=ckpt_path,
                answers_path=ans_path,
                include_possible_sleeping=True,
            )
            self.assertEqual(st_opt["sleeping_suspects"], [])
            self.assertEqual(st_opt["answers"]["A5"], "")
            self.assertEqual(len(st_opt["possible_sleeping_suspects"]), 1)
            self.assertEqual(
                st_opt["possible_sleeping_suspects"][0]["kind"], "possible_sleeping"
            )

    def test_live_file_follower_appends_and_updates_console_state(self):
        with tempfile.TemporaryDirectory() as td:
            cells = {
                "S1-1": {
                    "cell_id": "S1-1",
                    "site_id": "S1",
                    "cluster": "CL1",
                    "vendor": "ALPHA",
                    "band_mhz": 700,
                    "status": "active",
                    "decommissioned_at": None,
                    "decomm_ts": None,
                    "decomm_slot": None,
                }
            }
            ckpt_path = os.path.join(td, "checkpoint.db")
            _create_test_sqlite_checkpoint(
                ckpt_path,
                cells,
                [("S1-1", 0, 1, 1000, 10.0, 1, 0, 1, 300)],
                {"ALPHA": 10.0},
                {
                    "handover_ref": "NOC-8062",
                    "A1": 1,
                    "A2": 0.0,
                    "A3": 0,
                    "A4": 10.0,
                    "A5": "",
                },
            )
            feed_path = os.path.join(td, "live_feed.csv")
            with open(feed_path, "w", encoding="utf-8") as fh:
                fh.write("ingest_seq,ts,cell_id,dl_bytes_total,prb_util,rrc_conn,drop_calls,call_attempts,avail_sec\n")

            follower = LiveFileFollower(feed_path, checkpoint_path=ckpt_path)
            self.assertIsNone(follower.poll_once())

            # Append two down slots + one malformed line
            with open(feed_path, "a", encoding="utf-8") as fh:
                fh.write("2,2026-12-07T00:05:00Z,S1-1,1000,0.0,0,0,0,0\n")
                fh.write("3,BAD_TS,S1-1,1000,0.0,0,0,0,0\n")
                fh.write("4,2026-12-07T00:10:00Z,S1-1,1000,0.0,0,0,0,0\n")

            with self.assertLogs("noc.pipeline", level="WARNING"):
                st1 = follower.poll_once()
            self.assertIsNotNone(st1)
            self.assertEqual(st1["diagnostics"]["late_update"]["gaps_filled"], 2)
            self.assertEqual(st1["diagnostics"]["late_update"]["malformed_rows"], 1)
            self.assertEqual(st1["answers"]["A7"], 0)

            server = ConsoleServer(
                ("127.0.0.1", 0), st1, live_enabled=True, live_file=feed_path
            )
            try:
                self.assertEqual(server.overview_payload["live"]["seq"], 0)
                self.assertEqual(server.overview_payload["headline"]["unplanned_incidents"], 0)

                # Polling with no new bytes returns None
                self.assertIsNone(follower.poll_once())

                # Append 3rd consecutive down slot -> incident created & console updated
                with open(feed_path, "a", encoding="utf-8") as fh:
                    fh.write("5,2026-12-07T00:15:00Z,S1-1,500001000,0.0,0,0,0,0\n")

                st2 = follower.poll_once()
                self.assertIsNotNone(st2)
                server.update_state(st2)
                self.assertEqual(server.overview_payload["live"]["seq"], 1)
                self.assertEqual(server.overview_payload["headline"]["unplanned_incidents"], 1)
                self.assertEqual(server.overview_payload["headline"]["total_traffic_gb"], 0.50)
            finally:
                server.server_close()


if __name__ == "__main__":
    unittest.main()
