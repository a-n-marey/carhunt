"""GUI in a real browser (Playwright + headless Chromium) against the fixture data of test_gui.py.

Skipped when Playwright or its Chromium is not installed (`pip install playwright && playwright install chromium`).
The Refresh buttons are not clicked: they start `python -m carhunt.run`, which would read the real data/ folder.
"""
import json
import threading

import pytest

pw = pytest.importorskip("playwright.sync_api")

from carhunt import gui                                   # noqa: E402
from carhunt.common import Listing, now_utc             # noqa: E402
from carhunt.store import Store                          # noqa: E402
from tests.test_gui import env, protected                # noqa: E402,F401  (env is a fixture)

INJECT = '<img src=x onerror="window.__pwned=1">'


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:                           # browser binary missing
            pytest.skip(f"Chromium not available: {e}")
        b.devices = p.devices
        yield b
        b.close()


@pytest.fixture
def site(env):
    """The test_gui fixture plus one kept car with a hostile title, served on a free port."""
    tmp_path, cfg, app = env
    st = Store(cfg["paths"]["db"])
    run_at = st.latest_run("haraj")
    st.upsert(Listing("haraj", "13", "https://haraj.com.sa/13/", "راف فور 2019 " + INJECT, 52000, 2019, 120000,
                      "الرياض", "toyota_rav4", now_utc().isoformat(), description="<script>window.__pwned=2</script>"),
              None, run_at)
    st.commit()
    with open(tmp_path / "data/review_decisions.jsonl", "a") as f:
        f.write(json.dumps({"source": "haraj", "source_id": "13", "decision": "keep", "reasons": [], "notes": "test"}) + "\n")
    srv = gui.ThreadingHTTPServer(("127.0.0.1", 0), gui.make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield tmp_path, f"http://127.0.0.1:{srv.server_address[1]}/"
    srv.shutdown()
    srv.server_close()


def open_page(browser, url, **ctx):
    c = browser.new_context(**ctx)
    page = c.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.goto(url)
    page.wait_for_selector("#rows tr")
    return c, page, errors


def test_list_filters_and_injection(browser, site):
    _, url = site
    c, page, errors = open_page(browser, url)
    rows = page.locator("#rows tr")
    assert rows.count() == 3                                          # 3 kept; excluded + pending are not listed
    assert "awaiting" in page.text_content("#counts")
    page.select_option("#f-source", "carswitch")
    assert rows.count() == 1
    page.click("#clearBtn")
    page.check("#f-nores")                                            # the CarSwitch car is reserved
    assert rows.count() == 2
    page.click("#clearBtn")
    page.fill("#f-text", "سبورتاج")
    assert rows.count() == 1
    page.click("#clearBtn")
    page.check("#f-short")
    assert rows.count() == 1 and "Short list" in rows.first.text_content()
    page.click("#clearBtn")
    # hostile ad text renders as text, never as markup
    page.locator("#rows tr", has_text="Toyota Rav4").click()
    page.wait_for_selector("#detail.open h2")
    assert INJECT in page.text_content("#detail h2")
    assert "<script>" in page.text_content("#detailBody")
    assert page.locator("#rows img, #detailBody img, #detailBody script").count() == 0
    assert page.evaluate("window.__pwned") is None
    assert errors == []
    c.close()


def test_detail_notes_persist_and_copy(browser, site):
    tmp_path, url = site
    before = protected(tmp_path)
    c, page, errors = open_page(browser, url)
    c.grant_permissions(["clipboard-read", "clipboard-write"])
    page.locator("#rows tr", has_text="Short list").click()
    page.wait_for_selector("#detail.open h2")
    assert page.eval_on_selector("#detail h2", "e => getComputedStyle(e).direction") == "rtl"   # Arabic title
    assert "48 الف" in page.text_content("#detail .comment.seller")
    assert "+966500000000" in page.text_content("#detailBody")
    # favourite, status, note
    with page.expect_response(lambda r: "/api/note" in r.url and r.ok):
        page.click("#detail .actions .star")
    with page.expect_response(lambda r: "/api/note" in r.url and r.ok):
        page.select_option("#detail select", "to call")
    page.fill("#detail textarea", "اسأل عن الممشى")
    with page.expect_response(lambda r: "/api/note" in r.url and r.ok):
        page.click("#detail button:has-text('Save note')")
    page.click("#detail button:has-text('Copy summary')")
    clip = page.evaluate("navigator.clipboard.readText()")
    assert "48,000" in clip and "https://haraj.com.sa/10/" in clip and "+966500000000" in clip
    # survives a reload
    page.reload()
    page.wait_for_selector("#rows tr")
    page.check("#f-fav")
    assert page.locator("#rows tr").count() == 1
    note = json.loads((tmp_path / "data/gui_notes.json").read_text())["haraj:10"]
    assert note["fav"] is True and note["status"] == "to call" and note["note"] == "اسأل عن الممشى"
    assert protected(tmp_path) == before                              # decisions/shortlists untouched
    assert errors == []
    c.close()


def test_compare(browser, site):
    _, url = site
    c, page, errors = open_page(browser, url)
    assert page.is_disabled("#compareBtn")
    boxes = page.locator("#rows tr td:first-child input")
    boxes.nth(0).check()
    boxes.nth(1).check()
    page.click("#compareBtn")
    page.wait_for_selector("#compare.open")
    assert page.locator("#compareTable tr:first-child th").count() == 3   # label column + 2 cars
    assert errors == []
    c.close()


def test_phone_layout(browser, site):
    _, url = site
    c, page, errors = open_page(browser, url, **browser.devices["iPhone 13"])
    assert page.eval_on_selector("thead", "e => getComputedStyle(e).display") == "none"      # rows become cards
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")       # no sideways scroll
    page.locator("#rows tr").first.click()
    page.wait_for_selector("#detail.open h2")
    assert errors == []
    c.close()



def test_full_hunt_button(browser, site, monkeypatch):
    tmp_path, url = site
    from tests.test_gui import fake_claude
    monkeypatch.setattr(gui.shutil, "which", lambda name: None)
    c, page, errors = open_page(browser, url)
    page.click("#refreshBtn")
    page.wait_for_selector("#refresh.open")
    page.wait_for_function("() => document.getElementById('huntNote').textContent.length > 0")
    assert page.is_disabled("#huntBtn")                               # no Claude Code on this PC
    fake_claude(tmp_path, monkeypatch)
    page.evaluate("pollJob()")                                         # re-poll: now available
    page.wait_for_function("() => !document.getElementById('huntBtn').disabled")
    page.once("dialog", lambda d: d.accept())                          # "Start a full hunt?"
    page.click("#huntBtn")
    page.wait_for_function("() => /finished/.test(document.getElementById('jobState').textContent)")
    assert "exit code 0" in page.text_content("#jobState") and "review done" in page.text_content("#log")
    assert errors == []
    c.close()
