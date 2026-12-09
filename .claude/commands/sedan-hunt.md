---
description: Fetch used-SEDAN listings into their own report, review them, and produce the ranked shortlist.
argument-hint: "[sources, default carswitch,haraj,syarah]"
---

Run the sedan hunt: same pipeline and rules as `/car-hunt`, but with `--profile sedans`, so it uses `models_sedans.yaml`,
`config_sedans.yaml` and keeps everything in `data/sedans/` (own database, review queue, decisions, shortlist, report, sheet).
Never touch the SUV files in `data/`. Sources: $ARGUMENTS (default `carswitch,haraj,syarah`).

1. Run `python -m carhunt.run --profile sedans fetch --sources ${ARGUMENTS:-carswitch,haraj,syarah}`.
2. Review every line of `data/sedans/review_queue.jsonl` following **Review rules** and **Inspection rules** in `CLAUDE.md`
   (all of them apply to sedans). Append one JSON line per listing to
   `data/sedans/review_decisions.jsonl`. Before writing a decision, check the latest earlier decision for that id so a past
   exclusion is never silently turned into a keep.
3. Update `data/sedans/shortlist.json`, run `python -m carhunt.run --profile sedans report`, and show me the top 15 rows of
   `data/sedans/report.md`, the "probably sold" table if present, and the exclusion counts per stage.
4. Google Sheet: use a separate sheet from the SUV one (its id/link goes in `data/sedans/sheet.json`). Apply
   `data/sedans/sheet_diff.json` as in `CLAUDE.md`, then `python -m carhunt.run --profile sedans synced`. If the Sheets
   connector is missing, say so and stop there.
