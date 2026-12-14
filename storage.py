"""SQLite-backed checkpoint and telemetry storage (standard library sqlite3)."""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Dict, Iterator, List, Optional, Tuple

from rules import TOTAL_SLOTS, rule_r7_scale_prb

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cells (
    cell_id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    cluster TEXT NOT NULL,
    vendor TEXT NOT NULL,
    band_mhz INTEGER NOT NULL,
    status TEXT NOT NULL,
    decommissioned_at TEXT,
    decomm_ts INTEGER,
    decomm_slot INTEGER
);

CREATE TABLE IF NOT EXISTS maintenance (
    ticket TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    activity TEXT NOT NULL,
    start_ist TEXT NOT NULL,
    end_ist TEXT NOT NULL,
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    start_ts INTEGER NOT NULL,
    end_ts INTEGER NOT NULL,
    start_slot INTEGER NOT NULL,
    end_slot INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS cell_stats (
    cell_id TEXT PRIMARY KEY,
    clean_readings INTEGER NOT NULL,
    duplicates_dropped INTEGER NOT NULL,
    total_bytes INTEGER NOT NULL,
    restarts INTEGER NOT NULL,
    prb_sum_raw REAL NOT NULL,
    prb_cnt INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS readings (
    cell_id TEXT NOT NULL,
    slot_idx INTEGER NOT NULL,
    ingest_seq INTEGER NOT NULL,
    dl_bytes_total INTEGER NOT NULL,
    prb_raw REAL,
    rrc_conn INTEGER NOT NULL,
    drop_calls INTEGER NOT NULL,
    call_attempts INTEGER NOT NULL,
    avail_sec INTEGER NOT NULL,
    traffic_bytes INTEGER NOT NULL,
    PRIMARY KEY (cell_id, slot_idx)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);
"""

SHARD_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS readings (
    cell_id TEXT NOT NULL,
    slot_idx INTEGER NOT NULL,
    ingest_seq INTEGER NOT NULL,
    dl_bytes_total INTEGER NOT NULL,
    prb_raw REAL,
    rrc_conn INTEGER NOT NULL,
    drop_calls INTEGER NOT NULL,
    call_attempts INTEGER NOT NULL,
    avail_sec INTEGER NOT NULL,
    traffic_bytes INTEGER NOT NULL,
    PRIMARY KEY (cell_id, slot_idx)
) WITHOUT ROWID;
"""


def open_db(db_path: str) -> sqlite3.Connection:
    """Open a SQLite connection configured for fast local telemetry queries."""
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    return conn


def init_shard_db(shard_path: str) -> sqlite3.Connection:
    """Create a fresh per-worker SQLite shard database."""
    if os.path.exists(shard_path):
        os.remove(shard_path)
    conn = open_db(shard_path)
    conn.execute("PRAGMA journal_mode = OFF")
    conn.executescript(SHARD_SCHEMA_SQL)
    return conn


def init_checkpoint_db(db_path: str) -> sqlite3.Connection:
    """Create a fresh checkpoint SQLite database with the full schema."""
    if os.path.exists(db_path):
        os.remove(db_path)
    conn = open_db(db_path)
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.executescript(SCHEMA_SQL)
    return conn


def write_cells_and_maintenance(
    conn: sqlite3.Connection,
    cells: Dict[str, dict],
    maint_windows: List[dict],
) -> None:
    """Persist cell and maintenance metadata tables."""
    conn.executemany(
        """
        INSERT INTO cells (
            cell_id, site_id, cluster, vendor, band_mhz,
            status, decommissioned_at, decomm_ts, decomm_slot
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                c["cell_id"],
                c["site_id"],
                c["cluster"],
                c["vendor"],
                c["band_mhz"],
                c["status"],
                c["decommissioned_at"],
                c["decomm_ts"],
                c["decomm_slot"],
            )
            for c in cells.values()
        ],
    )
    conn.executemany(
        """
        INSERT INTO maintenance (
            ticket, site_id, activity, start_ist, end_ist,
            start_utc, end_utc, start_ts, end_ts, start_slot, end_slot
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                w["ticket"],
                w["site_id"],
                w["activity"],
                w["start_ist"],
                w["end_ist"],
                w["start_utc"],
                w["end_utc"],
                w["start_ts"],
                w["end_ts"],
                w["start_slot"],
                w["end_slot"],
            )
            for w in maint_windows
        ],
    )


def write_meta(conn: sqlite3.Connection, key: str, value: object) -> None:
    """Upsert a JSON metadata entry in the checkpoint DB."""
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value_json) VALUES (?, ?)",
        (key, json.dumps(value)),
    )


def read_meta(conn: sqlite3.Connection, key: str) -> object:
    """Read a JSON metadata entry from the checkpoint DB."""
    row = conn.execute(
        "SELECT value_json FROM meta WHERE key = ?", (key,)
    ).fetchone()
    if row is None:
        raise KeyError(f"Missing metadata key {key!r} in checkpoint DB")
    return json.loads(row[0])


def load_cells_from_db(conn: sqlite3.Connection) -> Dict[str, dict]:
    """Load cell metadata dictionary from checkpoint DB."""
    rows = conn.execute(
        """
        SELECT cell_id, site_id, cluster, vendor, band_mhz,
               status, decommissioned_at, decomm_ts, decomm_slot
        FROM cells
        """
    ).fetchall()
    return {
        r[0]: {
            "cell_id": r[0],
            "site_id": r[1],
            "cluster": r[2],
            "vendor": r[3],
            "band_mhz": r[4],
            "status": r[5],
            "decommissioned_at": r[6],
            "decomm_ts": r[7],
            "decomm_slot": r[8],
        }
        for r in rows
    }


def load_maintenance_from_db(conn: sqlite3.Connection) -> List[dict]:
    """Load maintenance windows from checkpoint DB."""
    rows = conn.execute(
        """
        SELECT ticket, site_id, activity, start_ist, end_ist,
               start_utc, end_utc, start_ts, end_ts, start_slot, end_slot
        FROM maintenance
        """
    ).fetchall()
    return [
        {
            "ticket": r[0],
            "site_id": r[1],
            "activity": r[2],
            "start_ist": r[3],
            "end_ist": r[4],
            "start_utc": r[5],
            "end_utc": r[6],
            "start_ts": r[7],
            "end_ts": r[8],
            "start_slot": r[9],
            "end_slot": r[10],
        }
        for r in rows
    ]


def load_cell_stats_from_db(conn: sqlite3.Connection) -> Dict[str, dict]:
    """Load per-cell aggregate stats from checkpoint DB."""
    rows = conn.execute(
        """
        SELECT cell_id, clean_readings, duplicates_dropped,
               total_bytes, restarts, prb_sum_raw, prb_cnt
        FROM cell_stats
        """
    ).fetchall()
    return {
        r[0]: {
            "clean_readings": r[1],
            "duplicates_dropped": r[2],
            "total_bytes": r[3],
            "restarts": r[4],
            "prb_sum_raw": r[5],
            "prb_cnt": r[6],
        }
        for r in rows
    }


def iter_cell_slot_arrays(
    conn: sqlite3.Connection,
) -> Iterator[Tuple[str, List[Optional[int]], List[Optional[int]], List[Optional[int]]]]:
    """Stream (cell_id, slot_traffic, slot_avail, slot_rrc) one cell at a time."""
    cur = conn.execute(
        """
        SELECT cell_id, slot_idx, traffic_bytes, avail_sec, rrc_conn
        FROM readings
        ORDER BY cell_id, slot_idx
        """
    )
    current_cid: Optional[str] = None
    slot_traffic: List[Optional[int]] = []
    slot_avail: List[Optional[int]] = []
    slot_rrc: List[Optional[int]] = []

    for cid, s, traf, avail, rrc in cur:
        if cid != current_cid:
            if current_cid is not None:
                yield current_cid, slot_traffic, slot_avail, slot_rrc
            current_cid = cid
            slot_traffic = [None] * TOTAL_SLOTS
            slot_avail = [None] * TOTAL_SLOTS
            slot_rrc = [None] * TOTAL_SLOTS
        if 0 <= s < TOTAL_SLOTS:
            slot_traffic[s] = traf
            slot_avail[s] = avail
            slot_rrc[s] = rrc

    if current_cid is not None:
        yield current_cid, slot_traffic, slot_avail, slot_rrc


def load_single_cell_series(
    db_path: str, cell_id: str, prb_scale: float
) -> Optional[dict]:
    """Load the 576-slot series for one cell directly from SQLite on demand."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
    try:
        exists = conn.execute(
            "SELECT 1 FROM cells WHERE cell_id = ?", (cell_id,)
        ).fetchone()
        if exists is None:
            return None

        traffic_mb: List[Optional[float]] = [None] * TOTAL_SLOTS
        prb: List[Optional[float]] = [None] * TOTAL_SLOTS
        avail_sec: List[Optional[int]] = [None] * TOTAL_SLOTS
        rrc_conn: List[Optional[int]] = [None] * TOTAL_SLOTS
        drop_calls: List[Optional[int]] = [None] * TOTAL_SLOTS
        call_attempts: List[Optional[int]] = [None] * TOTAL_SLOTS

        rows = conn.execute(
            """
            SELECT slot_idx, traffic_bytes, prb_raw, avail_sec,
                   rrc_conn, drop_calls, call_attempts
            FROM readings
            WHERE cell_id = ?
            ORDER BY slot_idx
            """,
            (cell_id,),
        )
        for s, traf, prb_raw, avail, rrc, drops, attempts in rows:
            if 0 <= s < TOTAL_SLOTS:
                traffic_mb[s] = round(traf / 1_000_000, 3)
                prb[s] = (
                    round(rule_r7_scale_prb(prb_raw, prb_scale), 2)
                    if prb_raw is not None
                    else None
                )
                avail_sec[s] = avail
                rrc_conn[s] = rrc
                drop_calls[s] = drops
                call_attempts[s] = attempts

        return {
            "traffic_mb": traffic_mb,
            "prb": prb,
            "avail_sec": avail_sec,
            "rrc_conn": rrc_conn,
            "drop_calls": drop_calls,
            "call_attempts": call_attempts,
        }
    finally:
        conn.close()


class LazyCellSeriesMap:
    """Mapping-like view querying SQLite on demand instead of holding 480x576 arrays in RAM."""

    def __init__(
        self,
        db_path: str,
        cells: Dict[str, dict],
        vendor_scales: Dict[str, float],
    ) -> None:
        self.db_path = db_path
        self.cells = cells
        self.vendor_scales = vendor_scales

    def __contains__(self, cell_id: object) -> bool:
        return isinstance(cell_id, str) and cell_id in self.cells

    def get(self, cell_id: str, default: Optional[dict] = None) -> Optional[dict]:
        meta = self.cells.get(cell_id)
        if meta is None:
            return default
        scale = self.vendor_scales.get(meta["vendor"], 1.0)
        res = load_single_cell_series(self.db_path, cell_id, scale)
        return res if res is not None else default

    def __getitem__(self, cell_id: str) -> dict:
        res = self.get(cell_id)
        if res is None:
            raise KeyError(cell_id)
        return res
