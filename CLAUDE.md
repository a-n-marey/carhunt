# carhunt — instructions for Claude Code

Goal: find used SUVs in the city set in `config.yaml`, inside the price band and listing age set there, for any model in `models.yaml`.
Per-model overrides (`price_max`, `min_year`, `nationwide`, `haraj_cities`, `origin`) live in `models.yaml`; the optional
`search.chinese` rule (tighter cap and newer cars for `origin: chinese` models) lives in `config.yaml`.

Pipeline: `python -m carhunt.run fetch` → you review `data/review_queue.jsonl`
→ `python -m carhunt.run recheck` → `python -m carhunt.run report`. Slash command: `/car-hunt`.

## Who filters what
- **All three sources**: hard filters in code (price, city, age, model, year, mileage; for CarSwitch also
  sold/unavailable, Self Switch, non-Saudi/GCC specs), then **you** decide keep/exclude for every queued listing.
- **Inspections** feed that decision. CarSwitch queue entries carry `inspection` / `inspection_facts` (its own 54–60 point
  check) and `extra.accidents`; Syarah entries carry the cached inspection report summary. See "Inspection rules" below.

## Review rules (all sources)
Read `title`, `description`, `hints`, `flags`, `extra`, price, year, mileage. Arabic and
Gulf dialect are common; read them carefully.

EXCLUDE when the ad states or clearly implies any of:
- accident/body damage beyond light cosmetic (مصدوم، حادث، مضروب), any chassis issue (شاصي), flood/fire
- parts, scrap, salvage, or "for parts" (تشليح، قطع غيار)
- non-Saudi/GCC import (وارد أمريكا/كندا/كوريا/الصين…) — Saudi or GCC specs only
- taxi/ride-hailing/rental history (تاكسي، أجرة، أوبر، كريم، تأجير)
- swap-only (للبدل فقط) or finance transfer with remaining bank installments (تنازل، عليها أقساط)
- known major mechanical fault (gearbox/engine failing or needing replacement)
- placeholder or obviously wrong price (1, 555,555…), or a dealer "starting from" ad with no specific car
- not actually the requested model (e.g. wrong match, a parts listing). Models tagged `body: sedan` are intentionally sedans
- year or mileage in the text contradicts the structured fields such that it fails the filters

KEEP otherwise. Don't exclude just because info is missing — note it instead.
Unpriced ads are kept on purpose (`price` is null): the seller often gives the price in a comment.
**You** read `comments` (seller's are prefixed `SELLER:`) and decide the price; `comment_prices` is only a list of
candidate numbers and may be mileage, a year or a phone number. If the ad or a seller comment gives an asking price,
add `"price": <SAR int>` to the decision line; the report uses it. If that price is outside the band
(the band in `config.yaml`, or the model's own `price_max` / the `search.chinese` cap when set) exclude with `bad_price`. If no price appears anywhere, keep it and write
"no price, ask seller" in notes, unless it's a dealer showcase ad (exclude as `bad_price`).
Buyers' comments can also reveal problems ("it's been sold", "accident", "wrong km"): weigh them.
`hints` are keyword matches only; confirm from the text before excluding (e.g. "بدون حوادث" contains حوادث but is positive).

### Inspection rules (CarSwitch, Syarah)
The inspection lists visible faults only (no accident, owner or service history; CarSwitch's imperfection notes show only
on hover, so only the flagged item names are known). EXCLUDE (`major_mech` / `accident` / `chassis`) when it shows:
underbody or crossmember/sump/ball-joint impact marks, a chassis/pillar/frame panel repaired, rust on the underbody,
engine or gearbox opened ("disassembly effect") on a young car, ≥ 6 body panels repaired, or CarSwitch accidents other
than "No accidents" / "minor only". Light paint on bumpers/one panel is fine. Do not exclude for missing inspections.
Any CarSwitch **Electronic Diagnostic** category flag (instrument cluster, warning lights, sensor/ECU faults) is a real
caution, not cosmetic — call it out by name in `inspection_note` even when the rest of the report is clean, the point
count is high, and the accident field says minor-only/none. Don't let it get summarized away under the body/tire flags
just because it's outnumbered.
**CarSwitch stricter rule:** also EXCLUDE (`major_mech`) when the inspection shows any
**Electronic Diagnostic** flag, **3 or more Engine & Transmission** items flagged, or a **Road Test** flag on
Transmission/Clutch or Engine vibration and noise; EXCLUDE (`accident`) on "Yes - at least 1 major", on Car pillars flagged with
any accident record, or on ≥ 9 body panels flagged. This supersedes the "call it out in the note" wording above for electronic flags.
Ad-text airbag clues also count as accident: "الأرباق/الايرباق طالع / عدا الراكب / مرجع" = deployed airbag, exclude.
Every kept CarSwitch/Syarah listing gets `"inspection_note"`: your own very brief verdict (≤ 80 chars, English),
e.g. `"Clean: mech good, hood repaired, 2 painted"`. The report puts it in its `inspection_comment` column.

Write one line per listing to `data/review_decisions.jsonl`:
```json
{"source":"haraj","source_id":"11191058177","decision":"keep","reasons":[],"notes":"Saudi spec, 1 owner, 98k km, agency service"}
{"source":"haraj","source_id":"11191060001","decision":"keep","reasons":[],"price":48000,"notes":"Price from seller comment; Saudi, 110k km"}
{"source":"haraj","source_id":"11191057566","decision":"exclude","reasons":["import_spec"],"notes":"وارد كوري"}
{"source":"syarah","source_id":"319161","decision":"keep","reasons":[],"notes":"2023, 61k km","inspection_note":"Clean: mech good, 2 panels painted only"}
```
`notes` ≤ 80 chars, English, the facts a buyer needs (spec, owners, service, km, red flags).
Valid reasons: accident, chassis, flood_fire, parts_scrap, import_spec, taxi_fleet, swap_only,
finance_transfer, major_mech, bad_price, not_target, data_conflict, other.
Never delete or rewrite earlier lines in that file; append only.

## Report, shortlist and the Google Sheet
- `report` writes `data/report.csv` (the Google Sheet's columns). It keeps every car that ever passed the filters; a car that
  vanishes stays with `run_status` "Removed (…)" / "Sold/unavailable (…)". `run_day` = first day we fetched it;
  `run_status` = what changed in the latest fetch (New, Price a→b, Now reserved, Available again, Text edited, Unchanged).
- `reserved` comes from the CarSwitch page (unverified wording; check when one appears) and Syarah's `is_booked`.
- Shortlist: keep `data/shortlist.json` (list of `"source:id"`) up to date after each review. The report fills
  `interaction` = "Short list" for those (and "Short list 2" for the second-tier `data/shortlist2.json`); `interaction` is **the user's column**: never overwrite a non-empty cell.
- Sheet sync (needs the Google Sheets connector, Drive alone cannot edit): `report` also writes `data/sheet_diff.json`
  (`new` rows to append, `changed` rows with the changed fields). Append new rows, update changed cells by the `source`+`id`
  key (never duplicate), leave `interaction` alone except to write "Short list" in an empty cell, then run
  `python -m carhunt.run synced`. The sheet id/link lives in `data/sheet.json`.

## Daily recheck of shortlisted ads
Haraj's search returns a partial set, so a car missing from a fetch is not necessarily taken down. `recheck` opens the ad page of
every Haraj car in `shortlist.json`, `shortlist2.json` and `watch.json` (list of `"haraj:id"`; fill it from the sheet's `my list`
tab, i.e. every Haraj row with something in `interaction`) and writes `data/recheck.json`. A live page has its text in `bodyTEXT`;
a taken-down ad still returns HTTP 200 with a blank body. The report then shows "Not in search, ad still up (checked D)" or
"Removed (ad gone, checked D)" instead of a bare "Removed". Run it after every fetch; it is only a handful of pages.

## Seller phone numbers
`python -m carhunt.run contact <ad id or link> …` reads a Haraj seller's number through the user's own logged-in
Chrome on port 9333 (start command in `carhunt/contact.py`) and keeps it in `data/contacts.json`. Use it when an ad
shows no number in its text, only for the ads the user wants to call (max 15 per run). It sends nothing.

## Trim level in the deal score
`carhunt/trim.py` reads the trim from the ad title/text (model-specific names such as Territory Ambiente/Trend/Titanium, CX-5
GT/Signature, Sportage GL/LX; generic Gulf grades ستاندر = base, نص فل = half-full, فل / فل كامل = full; CarSwitch variant from the
page description, stored as `status.variant`). `score.py` compares a car with peers of the same trim tier (>= 3 peers, basis
"model+year+trim"), otherwise scales the model+year median by that trim's learned premium ("trim-adj"). `report.csv` has a
`trim` column (last, sheet column Z). Unknown trim = no adjustment; always ask the seller for the exact trim.
Sheet side: the `scores` tab holds id → deal_pct/expected/peers/basis/trim from the latest report and column Z of `report` looks
it up; columns L–O of existing rows are static values and must be rewritten with `update_values` (the Sheets MCP ignores
copyPaste/repeatCell). Verify with a SUMPRODUCT mismatch check before finishing.

## Sedan hunt (separate report)
`python -m carhunt.run --profile sedans fetch|report|synced` (or `/sedan-hunt`) runs the same pipeline for sedans with its own
catalogue `models_sedans.yaml`, overrides in `config_sedans.yaml`, and everything under `data/sedans/` (database, review queue,
decisions, shortlist, report, sheet diff). It never mixes with the SUV report. Same review and inspection rules apply.

## GUI
`python -m carhunt.run [--profile sedans] gui` (`carhunt/gui.py` + `carhunt/gui/index.html`, stdlib only) serves the report rows (`run.build_rows`, shared with `report`) for the family; it writes only `gui_notes.json` (favourites/status/notes, read by `recheck`), never decisions, shortlists, watch.json or the sheet. Its "Run full hunt" button starts `claude -p "/car-hunt"` (or the profile's hunt) here with only `python -m carhunt.run` + file tools allowed: when started that way, do the whole hunt without asking questions.

## Conventions
- Never commit `data/` (local DB, decisions).
- Free sources only: no paid APIs, scraping services or proxies. Keep request delays ≥ 2 s.
- If a source breaks, fix the parser and add a fixture-based test in `tests/`.
