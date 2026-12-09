# carhunt — agent notes

Used-SUV finder for Saudi Arabia scraping CarSwitch, Haraj and Syarah. See `README.md`
for behavior. `CLAUDE.md` is the source of truth for the Haraj/Syarah review rules —
read it in full before doing the review step.

## Commands

- Use the existing venv: `.venv/bin/python` (Python 3.14; `.python-version` pins it). If missing,
  follow the `uv`/`venv` setup in `README.md`.
- Tests: `.venv/bin/python -m pytest -q` — offline, ~0.3 s for the full suite.
- Single test: `.venv/bin/python -m pytest tests/test_pipeline.py::test_hard_filter -q`
- Pipeline: `.venv/bin/python -m carhunt.run fetch [--sources carswitch,haraj,syarah]`
  → review `data/review_queue.jsonl` → `.venv/bin/python -m carhunt.run report`
- Playwright Chromium (`playwright install chromium`) is needed for CarSwitch's WAF challenge
  and Syarah inspection reports.
- Syarah inspection reports: `.venv/bin/python -m carhunt.run reports [--only id1,id2]`
  (cached in `data/syarah_reports.json`). `--show id1,id2` prints the full report live; add `--save` to
  write `data/inspections/<id>.md` (category totals, every defect/body note, finding-photo links).
- No lint, formatter, typecheck or CI config exists. pytest is the only check.

**Do not run a full `fetch` casually.** It hits live sites with ≥ 2 s delays and takes
~15–40 minutes. Tests never hit the network.

## Pipeline invariants

- `fetch` writes `data/review_queue.jsonl` and updates `data/carhunt.sqlite` + `data/last_run.json`;
  `report` requires those files. Never hand-write the report from scratch.
- Code applies hard filters (price band, city, age, year, mileage, model). Only Haraj/Syarah
  listings reach the review queue; CarSwitch is filtered entirely in code.
- `data/review_decisions.jsonl` is **append-only** — never delete or rewrite existing lines.
  Decisions are loaded into a dict keyed by `(source, source_id)`, so appending a corrected
  decision overrides the earlier one.
- Ads edited since their last review are re-queued on the next fetch; that is expected.
- A `fetch --sources X` deliberately preserves the other sources' pending queue entries and stats.
- Unpriced ads are queued on purpose (`price` is null) with comments attached. Code never guesses
  the price; the reviewer supplies `"price": <int>` in the decision when the ad/comment states one.
- `_read_jsonl` splits on `"\n"` only (not `str.splitlines()`): ad text can contain U+2028/U+0085.
  Do not "clean this up".
- `data/` is gitignored and contains real persistent state (SQLite history, decisions). Do not
  delete or reset it to make tests pass.

## Config and catalogue

- `config.yaml` owns the search band, city aliases, Chinese-model rule, per-source switches and
  request delays. `models.yaml` owns the catalogue: add models there, not in code.
- A model entry needs `carswitch: [make, model]` slugs, `syarah_make`, and Arabic + English
  `match` substrings. Matching is longest-pattern-first; short/ASCII tokens get word boundaries.
- Haraj searches one keyword per model: the first Arabic `match` pattern, else the first pattern.
- Models tagged `origin: chinese` get the optional `search.chinese` limits from `config.yaml` when that block is set
  (price cap, max model age, year must be known).
- Words in `models.yaml` `exclude_keywords` drop a listing even when it matches a model.

## Sources and parser failures

- `carhunt/sources/carswitch.py` — JSON-LD listing pages + `/en/` detail-page status badges.
  CarSwitch returns `HTTP 202` with `x-amzn-waf-action: challenge` after a few pages; `_get`
  opens headless Chromium to obtain the `aws-waf-token` cookie and retries. Detail URLs must
  include `/en/` (the JSON-LD `url` omits it and serves the Arabic page without badges).
- `carhunt/sources/free_sources.py` — Haraj (GraphQL via `haraj_api.py`, HTML fallback) and
  Syarah (experimental, `window.FULL_PAGE_DATA`, JSON-LD fallback).
- When a source returns 0 rows, assume the markup/API changed: save a real page under
  `tests/fixtures/`, fix the parser, and add a fixture-based test. Never debug by repeatedly
  fetching the live site.
- Hard constraints: free/public sources only — no paid APIs, proxies or scraping services;
  keep request delays ≥ 2 s.
- Config, DB, report and queue paths resolve against the repo root (`common.ROOT`), not the
  current working directory.

## Workflow file

- `.claude/commands/car-hunt.md` documents the full Claude Code slash-command flow. OpenCode does
  not execute it automatically; perform the same three steps manually (fetch → review → report).
- For a dev-only check of review/report behavior, use the offline end-to-end test
  (`tests/test_pipeline.py::test_end_to_end`), which mocks sources and repoints `ROOT` to `tmp_path`.
