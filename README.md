PASTE-RECEIPT-HERE

# Night Shift Handover (`NOC-8062`)

An operations console and streaming telemetry pipeline built with the Python standard library and plain HTML, CSS, and JavaScript. Designed for an incoming NOC engineer to see within seconds what broke overnight, how much traffic was carried, and which cells appear available while carrying no traffic.

## Run Steps

1. Ensure `given_data/` contains `cells.csv`, `maintenance.csv`, and `kpi_5min.csv`.
2. Start the pipeline and web console with:
   ```bash
   python noc.py
   ```
   Optional flags:
   - `--port 8080` (or `PORT` environment variable) to change the HTTP port.
   - `--pipeline-only` to run the pipeline, write `answers.json`, print diagnostics, and exit.
3. Open `http://127.0.0.1:8080/` in a browser.

## Design & Architecture

- **Rule Isolation (`rules.py`)**: Each domain rule (`R1`–`R7`, decommission silence, and sleeping-cell detection) lives in its own small, pure function so individual rules can be modified cleanly on future change requests.
- **Streaming 4-Worker Pipeline (`pipeline.py`)**:
  - Reads `kpi_5min.csv` row by row with `csv.DictReader` without loading the file into memory.
  - Partitions rows deterministically by `cell_id` (`zlib.crc32(cell_id) % 4`) across 4 worker processes (`multiprocessing`) connected via bounded queues (`maxsize=512`).
  - Tracks the stream watermark (`max slot seen`) and finalises slots only once they are safely past the 2-hour late-arrival horizon (`slot_idx < watermark_slot - 24`), flushing remaining slots in strict chronological order at EOF.
  - Writes `answers.json` with `"handover_ref": "NOC-8062"` and builds the in-memory telemetry model.
- **HTTP API & Static Console (`noc.py` + `static/`)**:
  - `ThreadingHTTPServer` serves `/api/overview`, `/api/answers`, `/api/incidents`, `/api/suspects`, `/api/timeline`, `/api/cells`, and `/api/cell/<cell_id>` (every JSON response includes `"handover_ref": "NOC-8062"`), plus the zero-dependency HTML/CSS/JS console.
  - Timeline renders all 480 cells × 576 slots on `<canvas>` with a pinned cell-name column, Day 2 divider at slot 288, maintenance window shading, UTC + IST timestamps, light/dark themes, keyboard navigation, and Day 1 vs Day 2 traffic overlay charts.

## Sleeping-Cell Detection Method

To avoid false positives on cells that are naturally quiet at night, Day 2 slots (`288..575`, strictly before any `decommissioned_at`) are evaluated with strict criteria:

1. **Present & available evidence only**: Missing rows break a candidate run and are never treated as evidence. Each slot in a run must be present with `avail_sec > 0` and near-zero traffic (`<= 5 MB` per 5-minute slot).
2. **Minimum duration**: At least `12` consecutive slots (`1 hour`) on Day 2.
3. **Same-time Day 1 baseline**: Each slot `s` in the Day 2 run is paired with `s - 288` on Day 1 (requiring at least `12` present, available Day 1 slots).
4. **Strict drop & non-quiet baseline**: Day 1 median traffic at that exact time of day must be at least `20 MB/slot`, and Day 2 mean traffic must be `< 5%` of that Day 1 median.

On the handover dataset this identifies `MH1660-3`, `MH1672-1`, `MH5438-3`, and `MH9369-2` (all carrying `0.00 MB/slot` with `0` RRC connections while reporting `avail_sec > 0`, compared to `158–895 MB/slot` medians on Day 1).

## Data Discrepancy (Vendor PRB Scale)

The data dictionary stated that vendor `BRAVO` reports `prb_util` as a ratio (`0–1`). Streaming telemetry proves the opposite:

- `ALPHA`: observed max `99.5`, mean `42.15%` (already percentage `0–100`)
- `BRAVO`: observed max `99.5`, mean `42.08%` (already percentage `0–100`)
- `CHARLIE`: observed max `0.995`, mean `0.4215` (reported as ratio `0–1`)

Per rule, the data wins over the dictionary: `rule_r7_detect_vendor_prb_scales()` infers each vendor's scale directly from observed non-empty maxima (`<= 1.0` triggers `×100`), normalising `CHARLIE` to `42.15%` and yielding an overall network mean PRB of `42.12%`.
