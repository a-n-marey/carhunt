"""carhunt CLI.

  python -m carhunt.run fetch  [--sources carswitch,haraj,syarah]
  python -m carhunt.run report
  python -m carhunt.run recheck     (daily: is each shortlisted Haraj ad still up?)
  python -m carhunt.run gui         (local web page over the report)

`fetch` pulls listings, applies hard filters (price band, city, listing age,
the SUV catalogue, year/mileage limits), checks CarSwitch status
and writes data/review_queue.jsonl for Haraj/Syarah listings that Claude Code
must review. `report` applies Claude's decisions, scores deals and writes
data/report.md + data/report.csv.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json

from . import contact
from .common import ROOT, Listing, ModelMatcher, hard_filter, load_profile, load_yaml, model_rules, now_utc
from .prescreen import comment_prices, hints
from .score import build_benchmarks, score
from .trim import detect as detect_trim, listing_text
from .sources import carswitch, free_sources, haraj_api, syarah_report
from .store import Store, listing_state


def _data(cfg, name: str):
    """Path of a file in this run's data folder (`data/` for the SUV hunt, `data/<profile>/` for a profile)."""
    return ROOT / (cfg or {}).get("data_dir", "data") / name


def _read_jsonl(path) -> list[dict]:
    p = ROOT / path
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").split("\n") if x.strip()]   # not splitlines(): U+2028 occurs inside ad text


def decisions(cfg) -> dict[tuple, dict]:
    return {(d["source"], str(d["source_id"])): d for d in _read_jsonl(cfg["paths"]["review_decisions"])}


def _queue_entry(l: Listing, changes: list[dict]) -> dict:
    """One review-queue line (what Claude reads when deciding keep/exclude)."""
    return {
        "source": l.source, "source_id": l.source_id, "url": l.url,
        "model_key": l.model_key, "year": l.year, "price": l.price,
        "mileage_km": l.mileage_km, "posted_at": l.posted_at, "updated_at": l.updated_at,
        "comment_count": l.comment_count, "changes": changes,
        "title": l.title, "description": l.description,
        "seller": l.seller, "hints": hints(l.title, l.description, l.price),
        "extra": {k: v for k, v in l.status.items() if k != "inspection"},
        "inspection_facts": carswitch.inspection_line(l.status) if l.source == "carswitch" else "",
        "inspection": l.status.get("inspection") if l.source == "carswitch" else None,
        "flags": l.flags,
        "comments": [("SELLER: " if c["by_seller"] else "") + c["body"] for c in l.comments],
        "comment_prices": comment_prices(l.comments),
    }


def cmd_requeue(cfg, catalogue, sources: list[str]) -> None:
    """Rebuild the review queue from the database (no fetching): every listing of the latest run of `sources`
    that passed the code filters and has no decision yet. Use it when a fetch was interrupted after storing."""
    store = Store(cfg["paths"]["db"])
    reviewed = decisions(cfg)
    cfg = {**cfg, "model_rules": model_rules(cfg, catalogue)}
    queue = [q for q in _read_jsonl(cfg["paths"]["review_queue"]) if q["source"] not in sources]
    n = dropped = 0
    for src in sources:
        latest = store.latest_run(src)
        for r in store.db.execute("SELECT * FROM listings WHERE source=? AND reject_reason IS NULL AND last_seen=?",
                                  (src, latest)).fetchall():
            if (src, r["source_id"]) in reviewed:
                continue
            l = Listing(**json.loads(r["payload"]))
            reason = hard_filter(l, cfg, r["first_seen"])      # filters may have been tightened since the fetch
            if reason is None and src == "carswitch":
                reason = carswitch.status_reject(l.status, cfg)
            if reason:
                store.db.execute("UPDATE listings SET reject_reason=? WHERE source=? AND source_id=?", (reason, src, r["source_id"]))
                dropped += 1
                continue
            queue.append(_queue_entry(l, [dict(c) for c in store.changes_for(src, r["source_id"])]))
            n += 1
    store.commit()
    if "syarah" in sources:
        _attach_syarah_inspections([q for q in queue if q["source"] == "syarah"], cfg, fetch=False)   # cached only: live fetching is slow
    qp = ROOT / cfg["paths"]["review_queue"]
    qp.write_text("".join(json.dumps(q, ensure_ascii=False) + "\n" for q in queue), encoding="utf-8")
    print(f"Review queue: {len(queue)} listings ({n} rebuilt from the database for {', '.join(sources)}; "
          f"{dropped} dropped by the current filters) -> {qp}")


def cmd_fetch(cfg, catalogue, sources: list[str]) -> None:
    store = Store(cfg["paths"]["db"])
    matcher = ModelMatcher(catalogue)
    cfg = {**cfg, "model_rules": model_rules(cfg, catalogue)}
    run_at = now_utc().replace(microsecond=0).isoformat()
    reviewed = decisions(cfg)
    queue: list[dict] = []
    stats: dict[str, dict[str, int]] = {}

    def handle(l: Listing):
        st = stats.setdefault(l.source, {})
        reason = hard_filter(l, cfg, store.first_seen(l))
        if reason is None and l.source == "carswitch":
            reason = carswitch.status_reject(l.status, cfg)
        hcfg = cfg["sources"]["haraj"]
        if l.source == "haraj" and hcfg.get("fetch_comments", True) and reason in (None, "no_price"):   # unpriced ads: look for the price in comments
            free_sources.attach_haraj_comments(l, hcfg["request_delay_sec"])   # Claude reads them at review
        store.upsert(l, reason, run_at)
        st[reason or "passed"] = st.get(reason or "passed", 0) + 1
        changes = [dict(c) for c in store.changes_for(l.source, l.source_id)]
        # an ad edited after we reviewed it gets reviewed again
        edited_now = any(c["kind"] == "edited" and c["seen_at"] == run_at for c in changes)
        if reason is None and ((l.source, l.source_id) not in reviewed or edited_now):
            queue.append(_queue_entry(l, changes))

    gens = {
        "carswitch": lambda: carswitch.fetch(cfg, catalogue),
        "haraj": lambda: free_sources.fetch_haraj(cfg, catalogue, matcher),
        "syarah": lambda: free_sources.fetch_syarah(cfg, catalogue, matcher),
    }
    for src in sources:
        if not cfg["sources"][src]["enabled"]:
            continue
        print(f"[{src}] fetching…")
        n = 0
        for l in gens[src]():
            handle(l)
            n += 1
        store.log_run(src, n, run_at)
        store.commit()
        print(f"[{src}] {n} listings: {stats.get(src, {})}")

    _attach_syarah_inspections(queue, cfg)
    # a single-source fetch must not wipe the other sources' pending queue entries or stats
    queue = [q for q in _read_jsonl(cfg["paths"]["review_queue"])
             if q["source"] not in sources and (q["source"], str(q["source_id"])) not in reviewed] + queue
    qp = ROOT / cfg["paths"]["review_queue"]
    qp.write_text("".join(json.dumps(q, ensure_ascii=False) + "\n" for q in queue), encoding="utf-8")
    lp = _data(cfg, "last_run.json")
    prev = json.loads(lp.read_text()) if lp.exists() else {"sources": [], "stats": {}}
    lp.write_text(json.dumps({"run_at": run_at,
                              "sources": sorted(set(prev["sources"]) | set(sources)),
                              "stats": {**prev["stats"], **stats}}, ensure_ascii=False, indent=1))
    print(f"\nReview queue: {len(queue)} listings -> {qp}")


def _attach_syarah_inspections(queue: list[dict], cfg, fetch: bool = True) -> None:
    """Syarah inspection summaries for queued Syarah cars, so the review can use them to exclude."""
    todo = [q for q in queue if q["source"] == "syarah"]
    if not todo:
        return
    path = _data(cfg, "syarah_reports.json")
    cache = json.loads(path.read_text()) if path.exists() else {}
    delay = cfg["sources"]["syarah"]["request_delay_sec"]
    for q in todo:
        sid = str(q["source_id"])
        if sid not in cache and fetch:
            try:
                s = syarah_report.fetch_report(sid, q["url"], delay)
            except Exception as e:                      # no browser installed / page changed: review without it
                print(f"  [syarah] inspection for {sid} failed: {e}")
                s = None
            if s:
                cache[sid] = s
                path.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
        q["inspection_facts"] = syarah_report.one_line(cache.get(sid)) if cache.get(sid) else ""
        q["inspection"] = cache.get(sid)
    print(f"  [syarah] inspections attached: {sum(1 for q in todo if q['inspection'])}/{len(todo)}")


def cmd_reports(cfg, only: list[str] | None = None, show: list[str] | None = None, save: bool = False) -> None:
    """Fetch Syarah inspection reports for kept Syarah cars into data/syarah_reports.json.

    With --show, print the full inspection report (all checks + body notes/photos) for the
    given ids instead of caching summaries. --save also writes data/inspections/<id>.md.
    """
    store = Store(cfg["paths"]["db"])
    delay = cfg["sources"]["syarah"]["request_delay_sec"]
    if show:
        out_dir = _data(cfg, "inspections")
        for sid in show:
            r = store.db.execute("SELECT * FROM listings WHERE source='syarah' AND source_id=?",
                                 (sid,)).fetchone()
            if not r:
                print(f"  [{sid}] not in the database — run fetch first")
                continue
            raw = syarah_report.fetch_full(r["url"], delay)
            if not raw:
                print(f"  [{sid}] no inspection report found")
                continue
            title = (r["title"] or f'{r["year"] or "?"} {r["model_key"] or ""}').strip()
            md = syarah_report.to_markdown(syarah_report.full(raw), title=title, url=r["url"])
            print(md)
            if save:
                out_dir.mkdir(parents=True, exist_ok=True)
                p = out_dir / f"{sid}.md"
                p.write_text(md, encoding="utf-8")
                print(f"  saved -> {p}")
        return

    path = _data(cfg, "syarah_reports.json")
    cache = json.loads(path.read_text()) if path.exists() else {}
    dec = decisions(cfg)
    for r in store.active(""):
        if r["source"] != "syarah" or (dec.get(("syarah", r["source_id"])) or {}).get("decision") != "keep":
            continue
        if (only and r["source_id"] not in only) or r["source_id"] in cache:
            continue
        s = syarah_report.fetch_report(r["source_id"], r["url"], delay)
        print(f"  {r['source_id']} {r['model_key']} -> {syarah_report.one_line(s) if s else 'no report'}")
        if s:
            cache[r["source_id"]] = s
            path.write_text(json.dumps(cache, ensure_ascii=False, indent=1))


CSV_COLUMNS = ["interaction", "run_day", "run_status", "reserved", "source", "id", "model", "year", "price",
               "price_change", "mileage_km", "deal_pct", "expected", "peers", "basis", "days_listed", "comments",
               "accidents", "inspection_comment", "inspection_facts", "bumped", "changes", "review", "url",
               "last_seen", "trim"]
VOLATILE = {"days_listed", "expected", "peers", "last_seen", "deal_pct", "interaction"}   # not worth a sheet update by themselves


def _day(iso: str | None) -> str:
    return (iso or "")[:10]


def _read_json(p) -> dict:
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _shortlist(cfg, name: str = "shortlist.json") -> set[str]:
    p = _data(cfg, name)
    return set(json.loads(p.read_text())) if p.exists() else set()


def _run_status(store: Store, r, rechecked: dict | None = None) -> tuple[str, bool]:
    """(what changed in the latest fetch of this car's source, still listed and passing?)"""
    latest = store.latest_run(r["source"])
    if r["last_seen"] != latest:
        rc = (rechecked or {}).get(f"{r['source']}:{r['source_id']}")     # direct check of the ad page (shortlisted cars)
        if rc and rc.get("live") is True:
            return f"Not in search, ad still up (checked {rc['checked']})", True
        if rc and rc.get("live") is False:
            return f"Removed (ad gone, checked {rc['checked']})", False
        return f"Removed (not listed since {_day(r['last_seen'])})", False
    if r["reject_reason"]:
        why = ("Sold/unavailable" if r["reject_reason"] == "cs_unavailable_or_sold"
               else f"No longer matches: {r['reject_reason']}")
        return f"{why} ({_day(latest)})", False
    if r["first_seen"] == latest:
        return "New", True
    parts = []
    for c in store.changes_for(r["source"], r["source_id"]):
        if c["seen_at"] != latest:
            continue
        if c["kind"] == "price" and c["old"] and c["new"]:
            parts.append(f"Price {int(c['old']):,}→{int(c['new']):,}")
        elif c["kind"] == "state":
            parts.append({"reserved": "Now reserved", "unavailable": "Now unavailable"}.get(
                c["new"], "Available again" if c["old"] in ("reserved", "unavailable") else c["new"]))
        elif c["kind"] == "edited":
            parts.append("Text edited")
        elif c["kind"] == "bumped":
            parts.append("Re-bumped")
    return "; ".join(parts) or "Unchanged", True


def cmd_recheck(cfg) -> None:
    """Open the ad page of every shortlisted (and watched) Haraj car and record whether it is still up.
    Haraj's search returns a partial set, so "not in this fetch" does not mean "taken down"."""
    ids = _shortlist(cfg) | _shortlist(cfg, "shortlist2.json") | _shortlist(cfg, "watch.json")
    ids |= {k for k, v in _read_json(_data(cfg, "gui_notes.json")).items() if v.get("fav")}   # GUI favourites
    ids = sorted(i for i in ids if i.startswith("haraj:"))
    delay = 2.5                                        # project rule: request delays >= 2 s
    rp = _data(cfg, "recheck.json")
    out = json.loads(rp.read_text()) if rp.exists() else {}      # keep earlier results for ads no longer on a shortlist
    for key in ids:
        live = haraj_api.ad_is_live(key.split(":", 1)[1], delay)
        if live is not None:
            out[key] = {"live": live, "checked": now_utc().date().isoformat()}
        print(f"  {key}: {'up' if live else 'gone' if live is False else 'unknown'}")
    rp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"Rechecked {len(ids)} shortlisted Haraj ads -> data/recheck.json")


def build_rows(cfg, catalogue, store: Store) -> tuple[list[dict], int, list, dict]:
    """(rows, pending, gone, last): the report rows (CSV columns plus title/city/tier/_active), the number of listings
    awaiting review, previously-passing listings gone from their source's latest run, and last_run.json.
    Shared by `report` and the GUI; takes an open Store (opening one writes to the database)."""
    lr = _data(cfg, "last_run.json")
    last = json.loads(lr.read_text()) if lr.exists() else {"run_at": None, "sources": [], "stats": {}}   # e.g. fetch interrupted before it was written
    dec = decisions(cfg)
    bench = build_benchmarks(store.market_rows())
    rp = _data(cfg, "syarah_reports.json")
    reports = json.loads(rp.read_text()) if rp.exists() else {}
    short = _shortlist(cfg)
    short2 = _shortlist(cfg, "shortlist2.json")      # second-tier shortlist
    rcp = _data(cfg, "recheck.json")
    rechecked = json.loads(rcp.read_text()) if rcp.exists() else {}

    rows, pending = [], 0
    for r in store.ever_kept():
        if r["model_key"] not in catalogue["models"]:      # model removed from models.yaml since it was seen
            continue
        key = (r["source"], r["source_id"])
        d = dec.get(key)
        if d is None:
            pending += r["reject_reason"] is None and r["last_seen"] == store.latest_run(r["source"])
            continue
        if d.get("decision") != "keep":
            continue
        payload = json.loads(r["payload"])
        r = dict(r)
        if d.get("price"):                        # price Claude read from the ad text or comments
            r["price"] = int(d["price"])
        if d.get("mileage_km"):                   # mileage Claude read from the ad text (structured field empty)
            r["mileage_km"] = int(d["mileage_km"])
        tier, tlabel = detect_trim(r["model_key"], listing_text(r["title"], r["payload"]))
        r["tier"] = tier
        sc = score(r, bench)
        status, active = _run_status(store, r, rechecked)
        age_ref = r["posted_at"] or r["first_seen"]
        cs = payload.get("status") or {}
        facts = (syarah_report.one_line(reports.get(r["source_id"])) if r["source"] == "syarah"
                 else carswitch.inspection_line(cs) if r["source"] == "carswitch" else "")
        rows.append({
            "interaction": ("Short list" if f"{r['source']}:{r['source_id']}" in short else
                            "Short list 2" if f"{r['source']}:{r['source_id']}" in short2 else ""),
            "run_day": _day(r["first_seen"]), "run_status": status,
            "reserved": "yes" if active and listing_state(payload) == "reserved" else "",
            "source": r["source"], "id": r["source_id"], "model": r["model_key"], "year": r["year"],
            "price": r["price"], "price_change": _price_change(r["price"], r["first_price"]),
            "mileage_km": r["mileage_km"], "deal_pct": sc["deal_pct"], "expected": sc["expected"],
            "peers": sc["peers"], "basis": sc["basis"],
            "days_listed": (now_utc() - dt.datetime.fromisoformat(age_ref)).days if age_ref else None,
            "comments": payload.get("comment_count"), "accidents": cs.get("accidents") or "",
            "inspection_comment": d.get("inspection_note", ""), "inspection_facts": facts,
            "bumped": _bump_note(r["posted_at"], payload.get("updated_at")),
            "changes": "; ".join(_change_str(c) for c in store.changes_for(r["source"], r["source_id"])),
            "review": d.get("notes", ""), "url": r["url"], "last_seen": _day(r["last_seen"]),
            "trim": tlabel,
            "title": r["title"], "city": r["city"], "tier": tier,
            "_active": active,
        })
    rows.sort(key=lambda x: (not x["_active"], x["deal_pct"] is None, -(x["deal_pct"] or 0)))
    return rows, pending, store.disappeared(last["sources"]), last


def cmd_report(cfg, catalogue) -> None:
    rows, pending, gone, last = build_rows(cfg, catalogue, Store(cfg["paths"]["db"]))
    _write_csv(cfg, rows)
    _write_md(cfg, [x for x in rows if x["_active"]], gone, pending, last)
    new, changed = _write_sheet_diff(rows, cfg)
    print(f"{len(rows)} cars in report ({sum(x['_active'] for x in rows)} listed now); {pending} awaiting review; "
          f"{len(gone)} possibly sold. Sheet diff: {new} new, {changed} changed -> data/sheet_diff.json")


def _row_key(r: dict) -> str:
    return f"{r['source']}:{r['id']}"


def _write_sheet_diff(rows: list[dict], cfg=None) -> tuple[int, int]:
    """Compare with what was last pushed to the Google Sheet (data/sheet_synced.json).

    The sheet is keyed on source:id, so a car is never added twice. The `interaction` column is the
    user's: only a new row may carry "Short list"; existing cells are never overwritten.
    """
    cur = {_row_key(r): {c: r[c] for c in CSV_COLUMNS} for r in rows}
    sp = _data(cfg, "sheet_synced.json")
    prev = json.loads(sp.read_text()) if sp.exists() else {}
    new = [cur[k] for k in cur if k not in prev]
    changed = []
    for k, row in cur.items():
        if k in prev:
            diff = {c: row[c] for c in CSV_COLUMNS if c not in VOLATILE and row[c] != prev[k].get(c)}
            if diff:
                changed.append({"key": k, "fields": diff, "row": row,
                                "shortlist_now": row["interaction"].startswith("Short list") and not prev[k].get("interaction", "").startswith("Short list")})
    out = {"columns": CSV_COLUMNS, "new": new, "changed": changed, "rows": cur}
    _data(cfg, "sheet_diff.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return len(new), len(changed)


def cmd_synced(cfg=None) -> None:
    """Call after the Google Sheet was updated from data/sheet_diff.json."""
    d = json.loads(_data(cfg, "sheet_diff.json").read_text())
    _data(cfg, "sheet_synced.json").write_text(json.dumps(d["rows"], ensure_ascii=False), encoding="utf-8")
    print(f"marked {len(d['rows'])} rows as synced")


def _bump_note(posted: str | None, updated: str | None) -> str:
    """'bumped 12d after posting' when the last update is well after the original post."""
    if not posted or not updated:
        return ""
    gap = (dt.datetime.fromisoformat(updated) - dt.datetime.fromisoformat(posted)).days
    return f"bumped {gap}d after posting" if gap >= 1 else ""


def _change_str(c) -> str:
    if c["kind"] == "price":
        return f"price {int(c['old']):,}→{int(c['new']):,}" if c["old"] and c["new"] else "price changed"
    return {"edited": "text edited", "bumped": "re-bumped"}.get(c["kind"], c["kind"])


def _price_change(price, first_price) -> int | None:
    """Price now minus the first price we saw: negative = dropped. None when either is unknown."""
    return price - first_price if price and first_price else None


def _n(v, fmt=",") -> str:
    return "–" if v is None else format(v, fmt)


def _write_csv(cfg, rows):
    p = ROOT / cfg["paths"]["report_csv"]
    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def _write_md(cfg, rows, gone, pending, last):
    s = cfg["search"]
    L = [f"# Riyadh {'sedan' if 'sedans' in cfg.get('data_dir', '') else 'SUV'} shortlist — {(last['run_at'] or '')[:16]} UTC",
         f"SAR {s['price_min']:,}–{s['price_max']:,} · listed ≤ {s['max_listing_age_days']} days · "
         f"sources: {', '.join(last['sources'])}",
         f"\nFetch stats: `{json.dumps(last['stats'], ensure_ascii=False)}`",
         f"\n**{len(rows)} cars** · {pending} still awaiting Claude review\n",
         "deal % = how far below the peer median asking price (same model/year, mileage-adjusted). "
         "Asking prices, not sale prices.\n",
         "| # | Deal % | Price | Expected | Model | Year | km | Days | Src | Notes | Link |",
         "|---|---|---|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(rows, 1):
        drop = f" ({r['price_change']:+,})" if r["price_change"] else ""
        extra = ", ".join(x for x in (r["run_status"] if r["run_status"] != "Unchanged" else "", r["reserved"] and "RESERVED", r["bumped"], r["changes"], r["comments"] and f"{r['comments']} comments") if x)
        note = " ".join(x for x in (r["review"], extra and f"[{extra}]", r["inspection_comment"] and f"<{r['inspection_comment']}>") if x).replace("|", "/")[:260]
        L.append(f"| {i} | {_n(r['deal_pct'], ',.1f')} | {_n(r['price'])}{drop} | {_n(r['expected'])} | "
                 f"{r['model']} | {_n(r['year'], 'd')} | {_n(r['mileage_km'])} | {_n(r['days_listed'], 'd')} | "
                 f"{r['source']} | {note} | [open]({r['url']}) |")
    if gone:
        L += ["\n## Disappeared since an earlier run (probably sold)",
              "| Model | Year | Last price | km | Days on market | Src |", "|---|---|---|---|---|---|"]
        for g in gone:
            start = g["posted_at"] or g["first_seen"]
            dom = (dt.datetime.fromisoformat(g["last_seen"]) - dt.datetime.fromisoformat(start)).days
            L.append(f"| {g['model_key']} | {_n(g['year'], 'd')} | {_n(g['price'])} | {_n(g['mileage_km'])} | {dom} | {g['source']} |")
    (ROOT / cfg["paths"]["report"]).write_text("\n".join(L) + "\n", encoding="utf-8")


def cmd_contact(ads: list[str], cdp: str):
    try:
        found = contact.fetch_contacts(ads, cdp_url=cdp)
    except contact.ContactError as e:
        raise SystemExit(f"contact: {e}")
    contact.save(found, ROOT / "data" / "contacts.json")
    for i, number in found.items():
        print(f"haraj:{i}  {number or 'no number'}")


def main():
    ap = argparse.ArgumentParser(prog="carhunt")
    ap.add_argument("--profile", default="", help="separate hunt with its own catalogue, database and report, e.g. sedans "
                                                  "(models_<profile>.yaml, config_<profile>.yaml, data/<profile>/)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--sources", default="carswitch,haraj,syarah")
    rq = sub.add_parser("requeue", help="rebuild the review queue from the database, without fetching")
    rq.add_argument("--sources", default="carswitch,haraj,syarah")
    sub.add_parser("report")
    sub.add_parser("recheck", help="check that each shortlisted/watched Haraj ad is still up (run daily)")
    sub.add_parser("synced", help="mark data/sheet_diff.json as pushed to the Google Sheet")
    ct = sub.add_parser("contact", help="seller phone of Haraj ads, through your logged-in browser (carhunt/contact.py)")
    ct.add_argument("ads", nargs="+", help="Haraj ad ids or links")
    ct.add_argument("--cdp", default=contact.CDP_URL)
    g = sub.add_parser("gui", help="local web page to browse, filter and share the report's cars (carhunt/gui.py)")
    g.add_argument("--port", type=int, default=8765)
    g.add_argument("--host", default="127.0.0.1", help="0.0.0.0 = reachable on your Wi-Fi (needs --token)")
    g.add_argument("--token", default="", help="word the other phones/laptops add to the link as ?token=WORD")
    rp = sub.add_parser("reports")
    rp.add_argument("--only", default="", help="comma-separated Syarah ids")
    rp.add_argument("--show", default="", help="comma-separated Syarah ids: print the full report (live)")
    rp.add_argument("--save", action="store_true", help="with --show: also write data/inspections/<id>.md")
    a = ap.parse_args()
    if a.cmd == "contact":
        cmd_contact(a.ads, a.cdp)
        return
    if a.cmd == "gui":                     # serves every profile; switch between them in the page
        from . import gui
        gui.serve(a.host, a.port, a.token, a.profile)
        return
    cfg, catalogue = load_profile(a.profile)
    if a.cmd == "reports":
        cmd_reports(cfg, [x for x in a.only.split(",") if x], [x for x in a.show.split(",") if x], a.save)
    elif a.cmd == "fetch":
        cmd_fetch(cfg, catalogue, [s.strip() for s in a.sources.split(",") if s.strip()])
    elif a.cmd == "requeue":
        cmd_requeue(cfg, catalogue, [x.strip() for x in a.sources.split(",") if x.strip()])
    elif a.cmd == "synced":
        cmd_synced(cfg)
    elif a.cmd == "recheck":
        cmd_recheck(cfg)
    else:
        cmd_report(cfg, catalogue)


if __name__ == "__main__":
    main()
