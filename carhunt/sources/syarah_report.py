"""Syarah per-car inspection report, read the way a visitor sees it.

The report is loaded by the car page's own JavaScript after the "Inspection Report" tab and
"View Full Inspection Report" button are clicked, so it is fetched with carhunt.browser
(headless Chromium, honest about being automated). Summaries are cached in
data/syarah_reports.json keyed by Syarah post id.
"""
from __future__ import annotations

import json
import re

from ..browser import render

TAB, BUTTON = "#tab-inspection-report", "#view-full-report-button"
BODY_PAINT = re.compile(r"paint|repaint", re.I)
BODY_REPAIR = re.compile(r"repair|replace|weld|putty", re.I)


def summarize(inspection: dict) -> dict:
    """Condense the raw `data.inspection` JSON into what a buyer cares about."""
    mech, points = [], 0
    for cat in inspection.get("car_report") or []:
        for sub in cat.get("sub") or []:
            points += 1
            if sub.get("rate_id") != 1:                        # 1 = good ("جيد")
                note = sub.get("damage_parts") or sub.get("rate") or ""
                mech.append(f"{cat.get('category_name_en', cat.get('category_name', '')).strip()}: "
                            f"{sub.get('name_en') or sub.get('name')} ({note})")
    body, painted, repaired = [], [], []
    for side in (inspection.get("external_body_parts") or {}).get("parts") or []:
        for sub in side.get("sub") or []:
            if sub.get("rate_id") == 1 and not sub.get("damage_parts"):
                continue
            dmg = sub.get("damage_parts") or "note"
            name = f"{side.get('category_name_en')}: {sub.get('name_en')} ({dmg})"
            body.append(name)
            if BODY_PAINT.search(dmg):
                painted.append(sub.get("name_en"))
            if BODY_REPAIR.search(dmg):
                repaired.append(sub.get("name_en"))
    return {"report_date": (inspection.get("report_date") or "").split("|")[-1].strip(),
            "chassis": inspection.get("chassis_number"), "points_checked": points,
            "mech_notes": mech, "body_notes": body,
            "painted": list(dict.fromkeys(painted)), "repaired": list(dict.fromkeys(repaired)),
            "note": inspection.get("report_note") or ""}


def one_line(s: dict) -> str:
    """Compact text for the report's `inspection` column."""
    if not s:
        return ""
    bits = [f"{s['report_date']}: {s['points_checked']} pts"]
    bits.append("mech: " + ("; ".join(s["mech_notes"][:3]) if s["mech_notes"] else "all good"))
    if s["repaired"]:
        bits.append("repaired w/o paint or fixed: " + ", ".join(s["repaired"]))
    if s["painted"]:
        bits.append("paint: " + ", ".join(s["painted"]))
    bits.append(f"{len(s['body_notes'])} body notes")
    return " | ".join(bits)


def _date(raw: dict) -> str:
    return (raw.get("report_date") or raw.get("original_report_date") or "").split("|")[-1].strip()


def full(raw: dict) -> dict:
    """Keep every check (category + result) and every body note with its photos."""
    mech = []
    for cat in raw.get("car_report") or []:
        checks = [{"name": (s.get("name_en") or s.get("name") or "").strip(),
                   "status": (s.get("rate") or "").strip(),
                   "ok": s.get("rate_id") == 1,
                   "damage": (s.get("damage_parts") or "").strip()}
                  for s in cat.get("sub") or []]
        mech.append({"name": (cat.get("category_name_en") or cat.get("category_name") or "").strip(),
                     "checks": checks})

    body = []
    for side in (raw.get("external_body_parts") or {}).get("parts") or []:
        parts = []
        for s in side.get("sub") or []:
            damage = (s.get("damage_parts") or "").strip()
            if s.get("rate_id") == 1 and not damage:
                continue
            photos = [i.get("img_big_url") or i.get("url") or i.get("img_big_alt_url")
                      for i in s.get("images_info") or []]
            parts.append({"name": (s.get("name_en") or s.get("name") or "").strip(),
                          "damage": damage or "note",
                          "photos": [p for p in photos if p]})
        if parts:
            body.append({"side": (side.get("category_name_en") or side.get("category_name") or "").strip(),
                         "parts": parts})

    return {"report_date": _date(raw),
            "chassis": raw.get("chassis_number"),
            "plate": raw.get("plate_number"),
            "points_checked": sum(len(c["checks"]) for c in mech),
            "mech": mech, "body": body,
            "maintained_notes": [str(n) for n in raw.get("maintained_notes") or []],
            "note": raw.get("report_note") or ""}


def to_markdown(r: dict, title: str = "", url: str = "") -> str:
    """Human-readable full report: category totals, every defect, and finding photos."""
    head = f"# Syarah inspection — {title}" if title else "# Syarah inspection"
    bits = [f"report {r['report_date'] or '?'}", f"{r['points_checked']} checks"]
    if r.get("chassis"):
        bits.append(f"chassis {r['chassis']}")
    if r.get("plate"):
        bits.append(f"plate {r['plate']}")
    lines = [head, " · ".join(bits)]
    if url:
        lines += ["", f"[{url}]({url})"]

    lines += ["", "## Mechanical", "| Category | Checks | Not good |", "|---|---|---|"]
    for cat in r["mech"]:
        bad = sum(1 for c in cat["checks"] if not c["ok"])
        lines.append(f"| {cat['name']} | {len(cat['checks'])} | {bad or '—'} |")
    bad_checks = [(cat["name"], c) for cat in r["mech"] for c in cat["checks"] if not c["ok"]]
    lines += ["", "### Mechanical notes" if bad_checks else "All checked mechanical items rated good."]
    for cat_name, c in bad_checks:
        extra = f" — {c['damage']}" if c["damage"] else ""
        lines.append(f"- **{cat_name} · {c['name']}**: {c['status']}{extra}")

    n_notes = sum(len(side["parts"]) for side in r["body"])
    lines += ["", f"## Body ({n_notes} notes)" if n_notes else "## Body\nNo body notes."]
    for side in r["body"]:
        for p in side["parts"]:
            photos = " ".join(f"[photo {i}]({u})" for i, u in enumerate(p["photos"], 1))
            lines.append(f"- **{side['side']} · {p['name']}** — {p['damage']}" + (f" · {photos}" if photos else ""))

    if r.get("maintained_notes"):
        lines += ["", "## Maintained", *[f"- {n}" for n in r["maintained_notes"]]]
    if r.get("note"):
        lines += ["", f"> {r['note']}"]
    return "\n".join(lines) + "\n"


def fetch_full(url: str, delay: float) -> dict | None:
    """Raw `data.inspection` JSON from the car page (needs the report tab + button clicks)."""
    page = render(url, delay=delay, click=[TAB, BUTTON], capture=r"include=inspection")
    for body in page.responses.values():
        data = (body or {}).get("data", {}) if isinstance(body, dict) else {}
        if data.get("inspection"):
            return data["inspection"]
    return None


def fetch_report(post_id: str, url: str, delay: float) -> dict | None:
    raw = fetch_full(url, delay)
    return summarize(raw) if raw else None
