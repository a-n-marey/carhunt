"""Seller phone number of a Haraj ad.

Haraj only gives the number to a logged-in visitor (anonymous calls answer "يجب تسجيل الدخول للتواصل"),
so this attaches to a Chrome that *you* started and logged in to, opens the ad and presses its "تواصل"
button, like you would. No password, cookie or token is read or stored.

Start that browser once (remote debugging on the local machine only), then log in to haraj.com.sa in it:

    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
        --remote-debugging-port=9333 --user-data-dir="$PWD/data/chrome_profile" https://haraj.com.sa

Use it for the few ads you actually want to call, not to collect numbers in bulk.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

CDP_URL = "http://127.0.0.1:9333"
MAX_PER_RUN = 15
MIN_DELAY = 2.0


class ContactError(RuntimeError):
    pass


def ad_id(value: str) -> str:
    """'haraj:11191592652', a full ad URL or a bare id -> '11191592652'."""
    m = re.search(r"(?<!\d)(\d{9,12})(?!\d)", value)
    if not m:
        raise ContactError(f"not a Haraj ad id or link: {value}")
    return m.group(1)


def parse_contact(payload: dict) -> str | None:
    """postContact response -> '+9665XXXXXXXX', or None when the ad shares no number."""
    c = ((payload or {}).get("data") or {}).get("postContact") or {}
    if "تسجيل الدخول" in (c.get("contactText") or ""):
        raise ContactError("not logged in to haraj.com.sa in that browser")
    digits = re.sub(r"\D", "", c.get("contactMobile") or c.get("contactText") or "")
    m = re.fullmatch(r"(?:00)?(?:966)?0?(5\d{8})", digits)
    return "+966" + m.group(1) if m else None


def fetch_contacts(ids: list[str], delay: float = MIN_DELAY, cdp_url: str = CDP_URL) -> dict[str, str | None]:
    ids = [ad_id(i) for i in ids]
    if len(ids) > MAX_PER_RUN:
        raise ContactError(f"{len(ids)} ads asked; the limit is {MAX_PER_RUN} per run")
    from playwright.sync_api import Error as PWError, sync_playwright

    out: dict[str, str | None] = {}
    with sync_playwright() as p:
        try:
            browser = p.chromium.connect_over_cdp(cdp_url)
        except PWError as e:
            raise ContactError(f"no browser at {cdp_url}; start it as described in carhunt/contact.py") from e
        page = browser.contexts[0].new_page()            # own tab, so open chats are left alone
        try:
            for i in ids:
                time.sleep(max(delay, MIN_DELAY))
                try:
                    page.goto(f"https://haraj.com.sa/{i}/", wait_until="domcontentloaded", timeout=45000)
                    button = page.locator("[data-testid=post-contact]").first
                    button.wait_for(timeout=15000)
                    page.wait_for_timeout(1500)            # let the page attach the click handler
                    with page.expect_response(lambda r: "queryName=postContact" in r.url, timeout=15000) as res:
                        button.click()
                    out[i] = parse_contact(res.value.json())
                except PWError as e:                      # ad taken down, no button, timeout
                    print(f"  [contact] {i}: {str(e).splitlines()[0]}")
                    out[i] = None
        finally:
            page.close()
    return out


def save(found: dict[str, str | None], path: Path) -> None:
    """Merge into data/contacts.json ({"haraj:id": "+966..."}); failures never erase a known number."""
    known = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    known.update({f"haraj:{i}": n for i, n in found.items() if n})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(known, ensure_ascii=False, indent=1), encoding="utf-8")
