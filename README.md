# carhunt — used-car finder for Saudi Arabia

Reads used-car listings straight from the **CarSwitch, Haraj and Syarah** websites, filters them with rules you set,
lets an AI assistant (Claude Code) read every remaining ad and the inspection results, and produces a ranked report that
shows how each asking price compares with the market for the same model, year, mileage and trim.

It needs no paid services, no API keys and no accounts. Everything it learns is stored locally in `data/`, which is never
committed.

> The default settings (city Riyadh, SAR 35–60k, listed ≤ 60 days) are examples. Change them in `config.yaml` and
> `models.yaml` for your own search. See [Configuration](#configuration).

## How it works

```
fetch  →  review  →  recheck  →  report
```

| Step | Who | What happens |
|---|---|---|
| `fetch` | code | Pulls listings from the three sources and applies hard filters: price band, city, listing age, model, year, mileage. For CarSwitch it also drops sold or unavailable cars, Self Switch cars and non-GCC specs. Writes `data/review_queue.jsonl`. |
| review | Claude Code (or you) | Reads each queued ad (title, text, comments, inspection results) and writes a keep/exclude decision to `data/review_decisions.jsonl`. The rules are in `CLAUDE.md`. |
| `recheck` | code | Opens the ad page of every shortlisted Haraj car to see whether it is still up. |
| `report` | code | Applies the decisions, scores each car against the market and writes `data/report.md` and `data/report.csv`. |

## Setup

Requires **Python ≥ 3.10** (developed on 3.14).

```bash
git clone <this repo> carhunt && cd carhunt
uv venv --python 3.14 && uv pip install -r requirements.txt
# or: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
source .venv/bin/activate
playwright install chromium        # CarSwitch's bot check and Syarah inspection reports need a headless browser
python -m pytest -q                # offline tests, no network
```

## Usage

### With Claude Code (recommended)

Open the folder in Claude Code and run:

```
/car-hunt                          # all three sources
/car-hunt carswitch,haraj          # chosen sources only
/sedan-hunt                        # the separate sedan report
```

Claude runs the fetch, reviews the queue under the rules in `CLAUDE.md`, writes the decisions, updates your shortlist,
runs `recheck` and `report`, and shows you the top of the ranked table. A full fetch waits 2 seconds between requests and takes
roughly 15–40 minutes. Run it about once a day so price drops and "probably sold" ads show up.

### By hand

```bash
python -m carhunt.run fetch                       # all sources
python -m carhunt.run fetch --sources carswitch   # one source (other sources' pending queue is kept)
# review data/review_queue.jsonl and append decisions to data/review_decisions.jsonl (format below)
python -m carhunt.run recheck                     # are the shortlisted Haraj ads still up?
python -m carhunt.run report                      # data/report.md + data/report.csv
```

### Commands

| Command | What it does |
|---|---|
| `fetch [--sources a,b]` | Fetch and filter. Sources: `carswitch`, `haraj`, `syarah`. Updates `data/carhunt.sqlite`, `data/last_run.json` and the review queue. |
| `requeue [--sources a,b]` | Rebuild the review queue from the database without fetching. |
| `report` | Apply decisions, score deals, write the report. Needs a prior `fetch`. |
| `recheck` | Check that each Haraj ad in `data/shortlist.json`, `data/shortlist2.json` and `data/watch.json` is still live. Results go to `data/recheck.json` and show in the report as "Removed (ad gone)" or "Not in search, ad still up". |
| `reports [--only id,id] [--show id,id] [--save]` | Syarah inspection reports. `--show` prints the full report; with `--save` it writes `data/inspections/<id>.md`. |
| `contact <ad id or link> …` | Reads a Haraj seller's number through *your own* logged-in Chrome (see [Seller phone numbers](#seller-phone-numbers)). |
| `synced` | Marks `data/sheet_diff.json` as pushed to your Google Sheet. |
| `gui [--port 8765] [--host H --token WORD]` | Local web page to browse, filter, compare and share the report's cars, see [GUI](#gui). |
| `--profile NAME <command>` | Runs any command for a separate hunt, see [Profiles](#profiles). |

### The review step and decision format

Every queued listing needs one decision line appended to `data/review_decisions.jsonl`. The file is **append-only**: never
delete or rewrite earlier lines; a later line for the same listing overrides the earlier one.

```json
{"source":"haraj","source_id":"11191058177","decision":"keep","reasons":[],"notes":"Saudi spec, 1 owner, 98k km"}
{"source":"haraj","source_id":"11191060001","decision":"keep","reasons":[],"price":48000,"notes":"Price from seller comment"}
{"source":"haraj","source_id":"11191057566","decision":"exclude","reasons":["import_spec"],"notes":"imported from Korea"}
{"source":"syarah","source_id":"319161","decision":"keep","reasons":[],"notes":"2023, 61k km","inspection_note":"Clean: mech good, 2 panels painted only"}
```

- `reasons` for an exclusion: `accident`, `chassis`, `flood_fire`, `parts_scrap`, `import_spec`, `taxi_fleet`, `swap_only`,
  `finance_transfer`, `major_mech`, `bad_price`, `not_target`, `data_conflict`, `other`.
- `price` is optional: add it when the ad or a seller comment states an asking price and the listing has none.
- `notes` is a short summary of the facts a buyer needs. `inspection_note` is your verdict on a CarSwitch/Syarah inspection.
- Unpriced ads are queued on purpose because sellers often state the price in a comment. The code never guesses a price.

The default review rules (what to exclude, how to read inspections) are written out in `CLAUDE.md`. Edit them to match what you
care about.

## GUI

A small web page over the same rows as `report`, for the people choosing the car together. No extra installs.

```bash
python -m carhunt.run gui                                  # opens http://127.0.0.1:8765 in your browser
python -m carhunt.run --profile sedans gui                 # starts on the sedan hunt (switch in the page too)
python -m carhunt.run gui --host 0.0.0.0 --token family42  # others on your Wi-Fi open http://<this pc>:8765/?token=family42
```

- **Cars**: filter by model, source, year, price, km, deal %, trim, listed now, favourites, short list, reserved,
  free text; click a column to sort. On a phone the table turns into cards.
- **Car panel**: ad text and comments (seller's highlighted), price/state history, Claude's review and inspection notes,
  the deal score in words, the seller's phone if `contact` found it, and a **Copy summary** button for WhatsApp.
- **★ favourite, status (to call / called / visited / rejected) and a private note** are kept in
  `data/gui_notes.json` (`data/<profile>/` for a profile). Favourited Haraj cars are included in `recheck`.
- **Compare**: tick 2–3 cars. **Refresh data** runs `recheck` or `report`.
- **Run full hunt** (in Refresh data) runs `claude -p "/car-hunt"` (or `/sedan-hunt`, or the selected profile) through the
  Claude Code CLI on the PC that serves the page: fetch, Claude's review, recheck and report, 15–40 minutes, on that
  PC's Claude subscription (no API key). The button is greyed out when `claude` is not installed. Claude may only run
  `python -m carhunt.run …` and read/edit files; anything else is refused, so run `/car-hunt` once by hand first.
- **Someone in another house**: install Tailscale on your PC and their phone, share the PC with them, start the GUI with
  `--host 0.0.0.0 --token WORD` and send them `http://<PC's Tailscale IP, 100.x.x.x>:8765/?token=WORD`. Use the IP, not
  the `.ts.net` name (the Host check refuses names). Never port-forward it to the internet: the link can start runs.
- **Their own search** (other budget, city or models): add `models_<name>.yaml` (copy `models.yaml`) and optionally
  `config_<name>.yaml` with only the settings that differ (see `config_sedans.yaml`). The profile appears in the page's
  switch and Run full hunt uses it.
- The GUI never changes the review decisions, shortlists, watch list or the Google Sheet itself (only the Claude run
  does, under the rules in `CLAUDE.md`). LAN mode needs `--token`; anyone with the link and token can see the cars, edit
  favourites/notes and start a full hunt, so share it only with family.

## Configuration

### `config.yaml`

| Key | Meaning |
|---|---|
| `search.city_ar`, `city_en`, `city_aliases` | City filter for Haraj, the CarSwitch path segment, and accepted spellings in listings. |
| `search.price_min`, `price_max` | Asking-price band in SAR. |
| `search.max_listing_age_days` | Ignore anything posted (or first seen) longer ago than this. |
| `search.keep_unpriced` | Keep ads with no price for review. |
| `search.min_year`, `max_mileage_km` | Hard year and mileage limits. |
| `search.new_car` | Drops brand-new dealer stock from Haraj and Syarah. |
| `search.chinese` | Optional (commented out): a tighter price cap and maximum model age for models tagged `origin: chinese`. |
| `filters.allowed_specs` | CarSwitch regional specs to keep (default Saudi and GCC). |
| `filters.carswitch` | Drop sold/unavailable and Self Switch cars; optionally require service history or a first owner. |
| `sources.*` | Switch each source on or off, pages per model, delays (keep ≥ 2 s) and Haraj options. |
| `paths.*` | Where the database, queue, decisions and reports live (under `data/`). |

### `models.yaml`

The catalogue of models to hunt. Each entry needs the CarSwitch `[make, model]` slugs, a `syarah_make` and the `match` spellings
(English and Arabic) used to recognise the model in ad titles.

```yaml
  mazda_cx5: {carswitch: [mazda, cx-5], syarah_make: mazda, match: ["cx-5", "cx5", "سي اكس 5"]}
```

Optional keys per model: `price_max` (a ceiling above the general band), `min_year`, `nationwide` with `haraj_cities`, and
`origin`. `exclude_keywords` at the top of the file ignores any listing whose text contains one of those words. A model that is not
listed is not searched.

### Profiles

A profile is a separate hunt with its own catalogue, its own settings and its own `data/<name>/` folder, so nothing mixes with the
default report. The repo ships one, `sedans`.

1. Copy `models.yaml` to `models_<name>.yaml` and trim it to the models you want.
2. Optionally add `config_<name>.yaml` with only the settings that differ; it is merged over `config.yaml`.
3. Run `python -m carhunt.run --profile <name> fetch`, and the same `--profile <name>` for `report`, `recheck` and `synced`.

## Output

Everything is written under `data/` (or `data/<profile>/`), which is gitignored:

| File | Contents |
|---|---|
| `carhunt.sqlite` | History of every listing seen, with price and text changes. |
| `review_queue.jsonl` | Listings waiting for a decision. |
| `review_decisions.jsonl` | Your decisions (append-only). |
| `report.md`, `report.csv` | The ranked report, and the same data as a spreadsheet. |
| `shortlist.json`, `shortlist2.json`, `watch.json` | Lists of `"source:id"` you maintain. The report marks them and `recheck` follows the Haraj ones. |
| `recheck.json`, `last_run.json` | Latest recheck and fetch statistics. |
| `contacts.json` | Seller numbers you fetched with `contact`. |
| `sheet_diff.json`, `sheet_synced.json` | Rows to add or change in your Google Sheet. |

### Reading the report

- **Deal %** compares the **asking** price with the market for the same model, year and mileage, using the other listings carhunt
  has seen. When the ad names the trim and at least 3 peers share it, it compares within that trim; otherwise it scales by the
  trim's learned premium. A high score is a reason to look closer, not proof of a bargain: get the car inspected and check its
  history.
- `run_day` is the day carhunt first saw the car; `run_status` says what changed in the latest fetch (New, Price a→b, Now reserved,
  Available again, Text edited, Unchanged). A car that disappears stays in the report as Removed or Sold/unavailable.
- `interaction` is your own column. Cars on your shortlists are pre-filled as "Short list" and "Short list 2", and an existing value is
  never overwritten.
- `inspection_comment` is the reviewer's own verdict; `inspection_facts` is the raw CarSwitch or Syarah summary.

### Google Sheet sync (optional)

`report.csv` imports into any spreadsheet. If you use Claude Code with a Google Sheets connector, it can also apply
`data/sheet_diff.json` (new rows and changed cells, keyed on `source` + `id` so nothing is duplicated) and then run
`python -m carhunt.run synced`. Put your sheet's id in `data/sheet.json`.

### Seller phone numbers

Haraj shows a seller's number only to logged-in visitors. `contact` attaches to a Chrome that **you** started and logged in to,
opens the ad and presses its contact button, as you would. No password or cookie is read or stored, and nothing is sent to
the seller. Start the browser once (the exact command is in `carhunt/contact.py`), log in to haraj.com.sa, then:

```bash
python -m carhunt.run contact 11191058177 https://haraj.com.sa/11191060001/
```

Use it for the few ads you actually want to call (at most 15 per run), not to collect numbers in bulk.

## How each source is read

| Source | How | Notes |
|---|---|---|
| CarSwitch | `/en/<city>/used-cars/{make}/{model}` plus each car's `/en/` page | Embedded listing data; status badges and the 54–60 point inspection are read from the car page. Behind an AWS WAF challenge: carhunt opens headless Chromium to get the `aws-waf-token` cookie, then reuses it. |
| Haraj | The GraphQL API the website itself uses | Server-side price, city and post-date filters; comments of ads that pass the filters; falls back to the HTML search page if the API fails. |
| Syarah | `/en/autos/{make}?page=N` | Experimental: reads the data embedded in the page, plus cached inspection reports. |

## Known limits

- Markup can change. If a source returns 0 listings, save a real page under `tests/fixtures/`, fix the parser
  (`carhunt/sources/carswitch.py` or `carhunt/sources/free_sources.py`) and add a fixture-based test. Don't debug by hammering the
  live site.
- Syarah may not give a post date; its listing-age rule then starts from carhunt's first sighting.
- CarSwitch inspection notes behind each flagged item only show on hover, so only the flagged item names are known.
- Prices are **asking** prices, not sale prices, and duplicate ads of the same car can distort the market figure.

## Responsible use

This reads public pages at low volume: slow requests (≥ 2 s apart), no logins, no paid proxies or scraping services. You are
responsible for following each site's terms of use and for how you use any contact details. The saved test pages in
`tests/fixtures/` have seller phone numbers and names replaced with placeholders.

## Development

```bash
python -m pytest -q                # whole suite, offline, a few seconds
python -m pytest tests/test_gui_browser.py -q   # GUI clicked through in headless Chromium (skipped without Playwright)
python -m pytest tests/test_pipeline.py::test_hard_filter -q
```

`AGENTS.md` has notes for AI coding agents (pipeline invariants, where the parsers live). `CLAUDE.md` holds the review rules.
