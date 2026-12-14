"""Night Shift Handover entrypoint: runs the streaming pipeline and serves the API + UI."""

from __future__ import annotations

import argparse
import gzip
import json
import mimetypes
import os
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

from pipeline import (
    DEFAULT_CHECKPOINT_PATH,
    HANDOVER_REF,
    LiveFileFollower,
    print_diagnostics,
    run_late_update,
    run_pipeline,
)
from rules import DAY2_START_SLOT, TOTAL_SLOTS

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")


def build_summary_sentence(state: dict) -> str:
    """Create a plain-English one-sentence summary of the night shift."""
    ans = state["answers"]
    diag = state["diagnostics"]
    traffic_gb = ans.get("A6", ans["A2"])
    unplanned = ans.get("A7", ans["A3"])
    mean_prb = diag.get("post_mean_prb_pct", ans["A4"])
    return (
        f"Across 480 cells over 48 hours, the network carried {traffic_gb:,.2f} GB "
        f"at {mean_prb:.2f}% mean PRB, with {unplanned} unplanned outages "
        f"({diag['planned_incidents']} planned maintenance) and "
        f"{diag['sleeping_cells_count']} sleeping-cell suspects needing immediate follow-up."
    )


def build_needs_attention(state: dict) -> List[dict]:
    """Combine sleeping suspects and unplanned incidents, sorted most severe first."""
    items: List[dict] = []
    for sus in state["sleeping_suspects"]:
        items.append(dict(sus))
    for inc in state["incidents"]:
        if not inc["planned"]:
            items.append(dict(inc))
    items.sort(key=lambda x: (-x["severity_score"], x["start_slot"], x["site_id"]))
    return items


class ConsoleServer(ThreadingHTTPServer):
    """HTTP server holding the pre-computed pipeline state in memory."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple,
        state: dict,
        live_enabled: bool = False,
        live_file: Optional[str] = None,
    ) -> None:
        self._lock = threading.RLock()
        self.live_enabled = live_enabled
        self.live_file = live_file
        self.live_seq = 0
        self.state = state
        self.overview_payload = self._make_overview(
            state, live_enabled=live_enabled, live_seq=self.live_seq, live_file=live_file
        )
        self.timeline_payload = self._make_timeline(state)
        super().__init__(server_address, ConsoleRequestHandler)

    def update_state(self, new_state: dict) -> None:
        """Atomically swap pipeline state and cached API payloads for live mode."""
        with self._lock:
            self.live_seq += 1
            self.state = new_state
            self.overview_payload = self._make_overview(
                new_state,
                live_enabled=self.live_enabled,
                live_seq=self.live_seq,
                live_file=self.live_file,
            )
            self.timeline_payload = self._make_timeline(new_state)

    @staticmethod
    def _make_overview(
        state: dict,
        live_enabled: bool = False,
        live_seq: int = 0,
        live_file: Optional[str] = None,
    ) -> dict:
        ans = state["answers"]
        diag = state["diagnostics"]
        return {
            "handover_ref": HANDOVER_REF,
            "summary_sentence": build_summary_sentence(state),
            "answers": ans,
            "live": {
                "enabled": live_enabled,
                "seq": live_seq,
                "file": live_file,
            },
            "headline": {
                "unplanned_incidents": ans.get("A7", ans["A3"]),
                "planned_incidents": diag["planned_incidents"],
                "sleeping_suspects": diag["sleeping_cells_count"],
                "total_traffic_gb": ans.get("A6", ans["A2"]),
                "mean_prb_pct": diag.get("post_mean_prb_pct", ans["A4"]),
                "total_cells": len(state["cells"]),
                "decommissioned_cells": diag["decommissioned_cells"],
            },
            "needs_attention": build_needs_attention(state),
            "possible_sleeping_suspects": state.get("possible_sleeping_suspects", []),
            "maintenance_windows": state["maintenance_windows"],
            "diagnostics": diag,
        }

    @staticmethod
    def _make_timeline(state: dict) -> dict:
        return {
            "handover_ref": HANDOVER_REF,
            "total_slots": TOTAL_SLOTS,
            "day2_start_slot": DAY2_START_SLOT,
            "feed_start_utc": "2026-12-07T00:00:00Z",
            "feed_start_ist": "2026-12-07 05:30 IST",
            "rows": state["timeline"],
        }


class ConsoleRequestHandler(BaseHTTPRequestHandler):
    """Serves JSON API endpoints (every response includes handover_ref) and static UI."""

    server: ConsoleServer

    def log_message(self, format: str, *args: Any) -> None:
        # Keep console output focused on pipeline diagnostics and server lifecycle.
        return

    def _send_json(self, payload: Dict[str, Any], status: int = HTTPStatus.OK) -> None:
        if "handover_ref" not in payload:
            payload = {"handover_ref": HANDOVER_REF, **payload}
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        accept_enc = self.headers.get("Accept-Encoding", "")
        use_gzip = "gzip" in accept_enc and len(raw) > 2048
        if use_gzip:
            raw = gzip.compress(raw, compresslevel=5)

        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_file(self, file_path: str) -> None:
        if not os.path.isfile(file_path):
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        ctype, _ = mimetypes.guess_type(file_path)
        if not ctype:
            ctype = "application/octet-stream"
        with open(file_path, "rb") as fh:
            data = fh.read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8" if ctype.startswith("text/") or ctype.endswith("javascript") else ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        with self.server._lock:
            state = self.server.state
            overview_payload = self.server.overview_payload
            timeline_payload = self.server.timeline_payload

        if path == "/api/overview":
            self._send_json(overview_payload)
            return

        if path == "/api/answers":
            self._send_json(state["answers"])
            return

        if path == "/api/incidents":
            filter_type = query.get("type", ["all"])[0].lower()
            items = state["incidents"]
            if filter_type == "planned":
                items = [x for x in items if x["planned"]]
            elif filter_type == "unplanned":
                items = [x for x in items if not x["planned"]]
            self._send_json(
                {
                    "handover_ref": HANDOVER_REF,
                    "filter": filter_type,
                    "count": len(items),
                    "incidents": items,
                    "maintenance_windows": state["maintenance_windows"],
                }
            )
            return

        if path == "/api/suspects":
            possible = state.get("possible_sleeping_suspects", [])
            self._send_json(
                {
                    "handover_ref": HANDOVER_REF,
                    "count": len(state["sleeping_suspects"]),
                    "sleeping_suspects": state["sleeping_suspects"],
                    "possible_count": len(possible),
                    "possible_sleeping_suspects": possible,
                }
            )
            return

        if path == "/api/timeline":
            self._send_json(timeline_payload)
            return

        if path == "/api/cells":
            self._send_json(
                {
                    "handover_ref": HANDOVER_REF,
                    "count": len(state["cells"]),
                    "cells": state["cells"],
                }
            )
            return

        if path.startswith("/api/cell/"):
            cell_id = unquote(path[len("/api/cell/") :]).strip("/")
            series = state["cell_series"].get(cell_id)
            if series is None:
                self._send_json(
                    {"handover_ref": HANDOVER_REF, "error": f"Unknown cell: {cell_id}"},
                    status=HTTPStatus.NOT_FOUND,
                )
                return
            cell_meta = next((c for c in state["cells"] if c["cell_id"] == cell_id), None)
            site_id = cell_meta["site_id"] if cell_meta else ""
            cell_incidents = [inc for inc in state["incidents"] if cell_id in inc["cells"]]
            cell_sleeping = [s for s in state["sleeping_suspects"] if s["cell_id"] == cell_id]
            site_maint = [w for w in state["maintenance_windows"] if w["site_id"] == site_id]
            self._send_json(
                {
                    "handover_ref": HANDOVER_REF,
                    "cell": cell_meta,
                    "incidents": cell_incidents,
                    "sleeping": cell_sleeping,
                    "maintenance_windows": site_maint,
                    "day2_start_slot": DAY2_START_SLOT,
                    "total_slots": TOTAL_SLOTS,
                    "day1_traffic_mb": series["traffic_mb"][:DAY2_START_SLOT],
                    "day2_traffic_mb": series["traffic_mb"][DAY2_START_SLOT:],
                    "series": series,
                }
            )
            return

        if path.startswith("/api/"):
            self._send_json(
                {"handover_ref": HANDOVER_REF, "error": f"Endpoint not found: {path}"},
                status=HTTPStatus.NOT_FOUND,
            )
            return

        # Static UI routes
        if path == "/" or path == "/index.html":
            self._send_file(os.path.join(STATIC_DIR, "index.html"))
            return

        rel = path.lstrip("/")
        if rel.startswith("static/"):
            rel = rel[len("static/") :]
        safe_path = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not safe_path.startswith(STATIC_DIR):
            self.send_error(HTTPStatus.FORBIDDEN, "Forbidden")
            return
        self._send_file(safe_path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Night Shift Handover NOC Server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", "8080")),
        help="HTTP port (default 8080)",
    )
    parser.add_argument(
        "--pipeline-only",
        action="store_true",
        help="Run pipeline, write answers.json, print diagnostics, and exit",
    )
    parser.add_argument(
        "--late",
        default=None,
        help="Path to late KPI CSV (loads checkpoint without reading kpi_5min.csv)",
    )
    parser.add_argument(
        "--checkpoint",
        default=os.path.join(BASE_DIR, DEFAULT_CHECKPOINT_PATH),
        help="Path to SQLite checkpoint file (default checkpoint.db)",
    )
    parser.add_argument(
        "--include-possible-sleeping",
        action="store_true",
        help="Also detect sharp non-zero Day 2 drops as 'possible' (off by default)",
    )
    parser.add_argument(
        "--live",
        default=None,
        help="Optional CSV file path to tail for newly appended rows in live mode (off by default)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.0,
        help="Live mode poll interval in seconds (default 1.0)",
    )
    args = parser.parse_args()

    data_dir = os.path.join(BASE_DIR, "given_data")
    answers_path = os.path.join(BASE_DIR, "answers.json")

    if args.late:
        state = run_late_update(
            late_path=args.late,
            checkpoint_path=args.checkpoint,
            answers_path=answers_path,
            include_possible_sleeping=args.include_possible_sleeping,
        )
    else:
        state = run_pipeline(
            data_dir=data_dir,
            answers_path=answers_path,
            checkpoint_path=args.checkpoint,
            include_possible_sleeping=args.include_possible_sleeping,
        )
    print_diagnostics(state)

    if args.pipeline_only:
        return

    server = ConsoleServer(
        (args.host, args.port),
        state,
        live_enabled=bool(args.live),
        live_file=args.live,
    )
    stop_event = threading.Event()
    if args.live:
        follower = LiveFileFollower(
            watch_path=args.live,
            checkpoint_path=args.checkpoint,
            include_possible_sleeping=args.include_possible_sleeping,
            start_at_end=False,
        )

        def _live_loop() -> None:
            while not stop_event.wait(timeout=max(0.2, args.poll_interval)):
                try:
                    updated = follower.poll_once()
                    if updated is not None:
                        server.update_state(updated)
                        print_diagnostics(updated)
                        sys.stdout.flush()
                except Exception as exc:
                    print(f"Live follower error: {exc}", file=sys.stderr)

        t = threading.Thread(target=_live_loop, name="live-follower", daemon=True)
        t.start()
        print(f"Live mode enabled: tailing {args.live} every {args.poll_interval:.1f}s")

    print(f"Console UI ready at http://{args.host}:{args.port}/ (handover_ref={HANDOVER_REF})")
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down NOC console server.")
    finally:
        stop_event.set()
        server.server_close()


if __name__ == "__main__":
    main()
