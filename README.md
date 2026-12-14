DGP1.eyJ2IjoxLCJyIjoiMjMxMDI2IiwibiI6IlZhbGVuIERzaWx2YSIsInMiOjE3OTcyMjc1MTg3ODksImEiOnsiYTEiOiIyNzMyODAiLCJhMiI6IjY1NTc0LjYwIiwiYTMiOiIyNSIsImE0IjoiNDIuMTIiLCJhNSI6Ik1IMTY2MC0zLE1IMTY3Mi0xLE1INTQzOC0zLE1IOTM2OS0yIiwiYTYiOiI2NTU3NS41OSIsImE3IjoiMjIifSwidCI6eyJhMSI6WzI4OTU0NDEsMjg5ODUxNl0sImEyIjpbMjkyOTA0MiwyOTMyOTQxXSwiYTMiOlsyOTQyODMzLDI5NDMzNjBdLCJhNCI6WzI5NjQwMDYsMjk3MjI3OF0sImE1IjpbMjk4NDc4NiwyOTkyNTM5XSwiYTYiOls0MTgwMjA2LDQxODQzNzVdLCJhNyI6WzQxOTI0MzYsNDE5MjY3N119LCJjciI6NDAwMzg0OCwiZyI6NDI4MjIyNX0.1lghnjv

# Night Shift Handover (`NOC-8062`)

An operations console and streaming telemetry pipeline built with the Python standard library and a React (Vite) frontend compiled into `static/`. Designed for an incoming NOC engineer to see within seconds what broke overnight, how much traffic was carried, and which cells appear available while carrying no traffic.

## Run Steps

1. Ensure `given_data/` contains `cells.csv`, `maintenance.csv`, and `kpi_5min.csv`.
2. **Initial pass (builds `checkpoint.pkl` once)**:
   ```bash
   python noc.py
   ```
   Use `--pipeline-only` to run the pipeline, save `checkpoint.pkl`, write `answers.json` (`A1`–`A5`), print diagnostics, and exit without starting the HTTP server.
3. **Incremental late-row & rule-change update (does not open `kpi_5min.csv`)**:
   ```bash
   python noc.py --late given_data/kpi_late.csv
   ```
   Loads `checkpoint.pkl`, applies rows from `given_data/kpi_late.csv`, recomputes only affected cells, re-runs incident detection under the updated 3-slot R5 rule, updates `answers.json` with `A6` and `A7` (preserving `A1`–`A5`), and serves the post-change console at `http://127.0.0.1:8080/`.
4. Optional flags: `--port 8080` (or `PORT` env var) and `--checkpoint checkpoint.pkl`.

## Change Request: Late Rows, Checkpoint & Updated R5

- **One-pass checkpoint (`checkpoint.pkl`)**: Because no checkpoint existed originally, building `checkpoint.pkl` required one initial streaming pass over `kpi_5min.csv`. For every cell and slot, the checkpoint stores `(ingest_seq, dl_bytes_total, prb_util, rrc_conn, drop_calls, call_attempts, avail_sec)` along with pre-computed cell summaries and baseline `A1`–`A5`. `checkpoint.pkl` is excluded in `.gitignore`.
- **Late-row application (`--late`)**: `run_late_update()` loads `checkpoint.pkl` (never opening `kpi_5min.csv`) and reads `kpi_late.csv` row by row. Rows arriving past the 2-hour R2 window are accepted regardless of R2, while R1 (`highest ingest_seq wins`) still governs collisions: gaps are filled (`72` rows) and newer `ingest_seq` readings replace older ones (`25` rows). Traffic deltas (R3), availability, and PRB are recomputed **only for affected cells** (`31` of `480`), since updating one counter shifts the delta of the cell's subsequent reading.
- **Updated R5 rule (3 consecutive down slots)**: An incident now requires **3 or more consecutive down slots** (`avail_sec = 0`) per cell instead of 2 (`MIN_CONSECUTIVE_DOWN_SLOTS = 3` in `rules.py`). Overlapping sector incidents on the same site still merge into one site incident and classify as planned/unplanned via R6, producing post-change `A6 = 65575.59` GB and `A7 = 22` unplanned incidents while keeping baseline `A1`–`A5` intact.

## Design & Architecture

- **Rule Isolation (`rules.py`)**: Each domain rule (`R1`–`R7`, decommission silence, and sleeping-cell detection) lives in its own small, pure function so individual rules can be inspected and updated independently.
- **Streaming 4-Worker Pipeline (`pipeline.py`)**:
  - Reads `kpi_5min.csv` row by row with `csv.DictReader` without loading the file into memory.
  - Partitions rows deterministically by `cell_id` (`zlib.crc32(cell_id) % 4`) across 4 worker processes (`multiprocessing`) connected via bounded queues (`maxsize=512`).
  - Tracks the stream watermark (`max slot seen`) and finalises slots only once they are safely past the 2-hour late-arrival horizon (`slot_idx < watermark_slot - 24`), flushing remaining slots in strict chronological order at EOF.
- **HTTP API & Static Console (`noc.py` + `static/`)**:
  - `ThreadingHTTPServer` serves `/api/overview`, `/api/answers`, `/api/incidents`, `/api/suspects`, `/api/timeline`, `/api/cells`, and `/api/cell/<cell_id>` (every JSON response includes `"handover_ref": "NOC-8062"`), plus the pre-built React + Vite console in `static/` (with locally bundled IBM Plex fonts and no runtime Node dependency) showing post-change telemetry. A standalone static bundle with pre-rendered JSON API files is also available in `site/` (with `site/vercel.json` rewriting `/api/:path*` to `/api/:path*.json`).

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
