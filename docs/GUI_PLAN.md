# carhunt GUI — plan (v2, agreed after review)

Audience: 2–3 people (family/friends) choosing a car together. Goal: browse and filter the cars the pipeline already
found, see why each is a good or bad deal, mark favourites, and share a car in chat.
**Not** a product: no accounts, no cloud, no new dependencies, no JS build step. The review step stays Claude's.

## Shape

- `python -m carhunt.run [--profile sedans] gui [--port 8765] [--host 127.0.0.1] [--token WORD]` starts a local web
  server (stdlib `http.server.ThreadingHTTPServer`) and opens the browser (not in LAN mode).
- Backend: `carhunt/gui.py`, stdlib only. Frontend: one static file `carhunt/gui/index.html` (HTML + vanilla JS + CSS).
  UI labels in English; ad text rendered `dir="auto"` (Arabic reads right-to-left).
- LAN mode (`--host 0.0.0.0`) requires `--token`; first visit with `?token=…` sets a cookie, every API call checks it.

## One source of truth

Split `cmd_report` in `carhunt/run.py` into `build_rows(cfg, catalogue, store) -> (rows, pending, gone, last)` plus the
existing writing step. CLI `report` and the GUI both use it, so the GUI always matches `report.csv`.
- `build_rows` takes an already-open `Store` (opening a Store writes to the DB). The GUI opens **one** Store at startup
  (`check_same_thread=False`, guarded by a lock) and returns "data busy, retry" on `sqlite3.OperationalError`.
- Rows also carry `title`, `city`, `tier`, `_active` (CSV unchanged: `_write_csv` ignores extras, sheet diff reads only
  `CSV_COLUMNS`).
- GUI caches rows keyed on the mtimes of the DB and the data JSON files.
- CLI output must be byte-for-byte unchanged (test).

## Screens

1. **Cars** (home): table of report rows: deal %, price (+change), expected, model, year, km, trim, days listed, source,
   status, reserved, list badges (Short list / Short list 2 read-only, ★ favourite from the GUI).
   Filters (client-side): model, source, year from/to, price from/to, max km, min deal %, trim tier, listed-now only
   (default on), favourites only, short list only, hide reserved, free text over title/notes. Sort by any column;
   default = report order. Header: N shown / total, N awaiting Claude review, last fetch date, profile switch
   (SUVs / Sedans). Narrow screens (phone): one CSS media query turns rows into cards.
2. **Car detail** (side panel): title, description, comments (seller's highlighted), price/state history (`changes`),
   review notes, inspection note + facts, deal score in words, seller phone from `data/contacts.json` (shared file at
   the data root, as `contact.py` writes it), open-ad link.
   Actions: ★ favourite, status (`to call` / `called` / `visited` / `rejected`) and a private note → stored in
   `data/<profile dir>/gui_notes.json`. **Copy summary** button: plain text for WhatsApp (model, year, km, price,
   deal %, notes, inspection note, phone, link).
3. **Compare**: tick up to 3 cars → read-only side-by-side table built from the same rows (overlay, no extra state).
4. **Refresh**: buttons **Recheck** and **Report** only (short jobs), one at a time as a subprocess, log tail shown.
   Fetch + review stay with Claude (`/car-hunt`).

## API (JSON)

| Method | Path | Does |
|---|---|---|
| GET | `/` | index.html |
| GET | `/api/cars?profile=` | rows + gui notes + list memberships + header counts |
| GET | `/api/car/<source>/<id>?profile=` | description, comments, changes, contact |
| POST | `/api/note` | `{profile, key, fav?, status?, note?}` → gui_notes.json |
| POST | `/api/run` | `{profile, cmd: recheck|report}` |
| GET | `/api/run` | job state + last 200 log lines |

Safety: POSTs require `Content-Type: application/json` and a `Host` header of localhost/127.0.0.1 (or the bound host
in LAN mode); inputs validated (known profile, known key, known status, note ≤ 500 chars). All untrusted text rendered
with `textContent`, never `innerHTML`. Writes: temp file + rename under one `threading.Lock`.

## Rules kept

- GUI never writes `review_decisions.jsonl`, `shortlist*.json`, `watch.json`, or the sheet's `interaction` column.
- `cmd_recheck` additionally rechecks Haraj cars favourited in `gui_notes.json` (one line).
- Everything the GUI stores lives under `data/` (never committed). Request delays and sources unchanged.

## Tests (`tests/test_gui.py`, offline, fast)

Fixture SQLite + decisions in a temp data dir: `build_rows` output == what `report` writes (CSV unchanged); `/api/cars`
and `/api/car` shape; note/favourite write is atomic and validated; bad input rejected; token and Host checks; the GUI
never touches decisions/shortlist files. Existing tests stay green. `tests/test_gui_browser.py` (Playwright, headless Chromium, skipped if not installed) clicks through filters,
detail, favourite/status/note persistence, copy summary, compare, phone layout and an injection title.

## Steps

1. `build_rows` refactor + unchanged-output test.
2. `carhunt/gui.py` server, API, safety checks, `gui` sub-command, recheck favourites line.
3. `index.html`: Cars, filters, detail, favourites/notes, copy summary, compare, refresh, mobile CSS.
4. Tests, README "GUI" section, one line in CLAUDE.md.

## Out of scope

Review/decisions in the GUI, Fetch from the GUI, editing config/models, charts, sheet sync, internet hosting.
