---
description: Fetch used-SUV listings inside the configured band, review Haraj/Syarah ads, and produce the ranked shortlist.
argument-hint: "[sources, default carswitch,haraj,syarah]"
---

Run the full car hunt. Sources: $ARGUMENTS (default `carswitch,haraj,syarah`).

1. Run `python -m carhunt.run fetch --sources ${ARGUMENTS:-carswitch,haraj,syarah}`.
   - If a source returns 0 listings or errors, diagnose before continuing (save the live page to `tests/fixtures/`, then fix the parser: CarSwitch → `carhunt/sources/carswitch.py`; Haraj/Syarah → `carhunt/sources/free_sources.py`; add a test). Tell me what you changed.
2. Review every line of `data/review_queue.jsonl` following **Review rules** in `CLAUDE.md`. Append one JSON line per listing to `data/review_decisions.jsonl`.
3. Update `data/shortlist.json`, then run `python -m carhunt.run recheck` (is each shortlisted Haraj ad still up?) and `python -m carhunt.run report` and show me the top 15 rows of `data/report.md`, the "probably sold" table if present, and how many listings were excluded at each stage (from `data/last_run.json` plus your review counts).
4. Google Sheet (if the Sheets connector is available): apply `data/sheet_diff.json` as described under "Report, shortlist and the Google Sheet" in `CLAUDE.md`, then run `python -m carhunt.run synced`. If the connector is missing, say so and stop there.
