"""Render a page in a real (headless) browser and return what a visitor would see.

For pages whose data is loaded by their own JavaScript (e.g. the Syarah inspection report).
Free and local (Playwright + Chromium). It identifies itself honestly as automated: no
stealth plugins, no fingerprint masking, no challenge solving. If a site blocks automation,
this will be blocked too, and that is the end of the road for that site.

Usage:
    from carhunt.browser import render
    page = render(url, delay=2.0, click=["#tab-inspection-report", "#view-full-report-button"], capture=r"/post/view-online")
    page.text, page.html, page.responses  # responses: {url: parsed JSON or text}
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field


@dataclass
class Rendered:
    url: str
    status: int | None
    html: str
    text: str
    responses: dict[str, object] = field(default_factory=dict)


def render(url: str, delay: float = 2.0, wait_for: str | None = None, click: str | list[str] | None = None,
           capture: str | None = None, timeout_ms: int = 30000, locale: str = "en") -> Rendered:
    """Load `url`; optionally click a selector and wait for `wait_for`; capture JSON responses
    whose URL matches the regex `capture`. Sleeps `delay` seconds first (politeness)."""
    from playwright.sync_api import TimeoutError as PWTimeout, sync_playwright   # lazy: optional dependency

    time.sleep(delay)
    rx = re.compile(capture) if capture else None
    found: dict[str, object] = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(locale=locale)
            page = ctx.new_page()

            def on_response(r):
                if rx and rx.search(r.url):
                    try:
                        found[r.url] = r.json()
                    except Exception:
                        try:
                            found[r.url] = r.text()
                        except Exception:
                            pass

            page.on("response", on_response)
            resp = page.goto(url, wait_until="networkidle", timeout=timeout_ms)
            for sel in ([click] if isinstance(click, str) else click or []):
                try:
                    page.click(sel, timeout=10000)
                    page.wait_for_load_state("networkidle", timeout=timeout_ms)
                except PWTimeout:
                    pass
            if rx:                       # the call may land just after the page looks idle
                for _ in range(16):
                    if found:
                        break
                    page.wait_for_timeout(500)
            if wait_for:
                try:
                    page.wait_for_selector(wait_for, timeout=timeout_ms)
                except PWTimeout:
                    pass
            return Rendered(url, resp.status if resp else None, page.content(),
                            page.inner_text("body"), found)
        finally:
            browser.close()
