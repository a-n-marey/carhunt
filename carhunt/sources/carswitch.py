"""CarSwitch KSA: Riyadh listing pages per SUV model + detail-page status check.

Listing pages embed schema.org JSON-LD (ItemList -> mainEntity Car) with price,
model year and mileage; detail pages show badges/status as text, e.g.
"Safe Switch", "Self Switch", "GCC specs", "First owner: No",
"Service history: No", "We are sorry, this car is not available".
Parsing is defensive: if CarSwitch changes markup, fix the regexes below.
"""
from __future__ import annotations

import json
import re
import time
from typing import Iterator

import requests
from bs4 import BeautifulSoup

from ..common import Listing, to_int

BASE = "https://ksa.carswitch.com"
UA = {"User-Agent": "Mozilla/5.0 (personal car search; contact: owner)",
      "Accept-Language": "en"}
DETAIL_RX = re.compile(r"/en/(?P<city>[a-z\-]+)/used-car/(?P<make>[^/]+)/(?P<model>[^/]+)/(?P<year>\d{4})/(?P<id>\d+)")


def _browser_cookies(url: str, delay: float) -> dict:
    """Open `url` in headless Chromium to pass CarSwitch's AWS WAF JS challenge."""
    time.sleep(delay)
    try:
        from playwright.sync_api import TimeoutError as PWTimeout, sync_playwright
    except ImportError:
        print("  [carswitch] WAF challenge needs Playwright; run: playwright install chromium")
        return {}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(locale="en-US", user_agent=UA["User-Agent"])
                page = ctx.new_page()
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=30000)
                except PWTimeout:
                    pass
                for _ in range(10):              # the challenge is solved by page JS
                    if ("aws-waf-token" in {c["name"] for c in ctx.cookies()}
                            or "/used-car/" in page.content()):
                        break
                    page.wait_for_timeout(1000)
                return {c["name"]: c["value"] for c in ctx.cookies()}
            finally:
                browser.close()
    except Exception as e:                       # optional dependency/browser not installed
        print(f"  [carswitch] browser bootstrap failed: {e}")
        return {}


def _get(url: str, delay: float, session: requests.Session | None = None,
         retry: bool = True) -> str | None:
    time.sleep(delay)
    try:
        r = (session or requests).get(url, headers=UA, timeout=30)
    except requests.RequestException as e:
        print(f"  [carswitch] {url} -> {e}")
        return None
    if r.status_code == 202 and r.headers.get("x-amzn-waf-action") == "challenge":
        if not retry:
            print(f"  [carswitch] {url} -> WAF challenge (gave up)")
            return None
        print("  [carswitch] WAF challenge; opening a browser session…")
        session = session or requests.Session()
        session.cookies.update(_browser_cookies(url, delay))
        return _get(url, delay, session, retry=False)
    if r.status_code != 200:
        print(f"  [carswitch] {url} -> HTTP {r.status_code}")
        return None
    return r.text


def _url_city(url: str) -> str:
    m = DETAIL_RX.search(url)
    return m.group("city") if m else "riyadh"


def parse_listing_page(html: str, city: str) -> list[dict]:
    """Return raw cards: id, url, title, year, mileage, price, availability."""
    soup = BeautifulSoup(html, "html.parser")
    urls: dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        m = DETAIL_RX.search(a["href"])
        if m and (city is None or m.group("city") == city):
            urls[m.group("id")] = BASE + m.group(0)

    cards: dict[str, dict] = {}
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        items = data.get("itemListElement", []) if isinstance(data, dict) else []
        for it in items:
            car = it.get("mainEntity") or it.get("item") or it
            if not isinstance(car, dict):
                continue
            vin = str(car.get("vehicleIdentificationNumber", ""))
            cid = str(int(re.sub(r"\D", "", vin))) if re.search(r"\d", vin) else None
            if not cid:
                continue
            offers = car.get("offers") or {}
            url = urls.get(cid) or car.get("url") or ""
            # JSON-LD URLs omit /en/, which serves the Arabic page without status badges
            if url.startswith(BASE) and not url.startswith(BASE + "/en/"):
                url = BASE + "/en" + url[len(BASE):]
            cards[cid] = {
                "id": cid,
                "url": url,
                "title": car.get("name", ""),
                "year": to_int(car.get("vehicleModelDate")),
                "mileage": to_int((car.get("mileageFromOdometer") or {}).get("value")),
                "price": to_int(offers.get("price")),
                "available": "InStock" in str(offers.get("availability", "InStock")),
            }
    # fallback: anchors only (no JSON-LD)
    for cid, url in urls.items():
        if cid not in cards:
            m = DETAIL_RX.search(url)
            cards[cid] = {"id": cid, "url": url, "title": "", "year": int(m.group("year")),
                          "mileage": None, "price": None, "available": True}
        elif not cards[cid].get("url"):
            cards[cid]["url"] = url
    return list(cards.values())


def _specs(text: str) -> str | None:
    """Regional specs: 'Saudi specs' / 'Specs Korean' (detail grid); 'Non-GCC' badge as a last resort."""
    m = re.search(r"\b(Saudi|GCC|American|Canadian|Korean|Chinese|Japanese|European|Other)\s+specs", text, re.I) \
        or re.search(r"\bSpecs\s+(Saudi|GCC|American|Canadian|Korean|Chinese|Japanese|European|Other)\b", text, re.I)
    if m:
        return m.group(1).lower()
    return "non-gcc" if re.search(r"\bNon-GCC\b", text) else None


def parse_inspection(soup, text: str) -> dict:
    """CarSwitch's own inspection: N-point, date, per-section pass/imperfection counts, flagged items.

    The note behind each imperfection ('?') only shows on hover, so only the item names are known.
    """
    m = re.search(r"(\d+)-point inspection(?:\s+([A-Z][a-z]{2} \d{1,2}, \d{4}))?", text)
    if not m:
        return {}
    out: dict = {"points": int(m.group(1)), "date": m.group(2), "sections": [], "flagged": []}
    cur = None
    def is_node(t):
        if t.name == "p" and "leading-6" in (t.get("class") or []):
            return True
        return t.name == "img" and t.get("alt") == "imperfection" and \
            t.find_parent("div", class_=re.compile(r"justify-between"))
    for t in soup.find_all(is_node):
        if t.name == "p":
            counts = {}
            for d in t.parent.find_all("div", class_="flex items-center gap-1"):
                img, sp = d.find("img"), d.find("span")
                if img and sp and sp.get_text(strip=True).isdigit():
                    counts[img.get("alt")] = int(sp.get_text(strip=True))
            cur = {"name": t.get_text(strip=True), "ok": counts.get("passed", 0),
                   "imperfections": counts.get("imperfection", 0), "flagged": []}
            out["sections"].append(cur)
        else:
            row = t.find_parent("div", class_=re.compile(r"justify-between"))
            sp = row.find("span") if row else None
            name = sp.get_text(strip=True) if sp else None
            if name and cur is not None:
                cur["flagged"].append(name)
                out["flagged"].append(name)
    out["result"] = "Passed" if re.search(r"Car Health.{0,80}\bPassed\b", text) else None
    return out


def inspection_line(st: dict) -> str:
    """One-line facts for the report: '54 pts 2026-09-28 | accidents: minor only | flagged: Car Body 12 (Bonnet, ...)'."""
    ins = st.get("inspection") or {}
    parts = []
    if ins:
        parts.append(f"{ins['points']} pts" + (f" {ins['date']}" if ins.get("date") else ""))
    if st.get("accidents"):
        parts.append(f"accidents: {st['accidents']}")
    bad = [f"{s['name']} {s['imperfections']}" + (f" ({', '.join(s['flagged'][:4])})" if s["flagged"] else "")
           for s in (ins.get("sections") or []) if s["imperfections"]]
    if bad:
        parts.append("flagged: " + "; ".join(bad))
    return " | ".join(parts)


def parse_detail_page(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    full = " ".join(soup.get_text(" ").split())
    # only read the main listing block: similar-car cards below carry their own badges
    cut = re.search(r"Similar [A-Z]|Other Similar Used Cars", full)
    text = full[: cut.start()] if cut else full
    st: dict = {}
    st["unavailable"] = bool(re.search(r"this car is not available", text, re.I)
                             or re.search(r"\bSold\b(?! prices)", text))
    st["switch_type"] = ("safe" if "Safe Switch" in text else
                         "self" if "Self Switch" in text else None)
    st["specs"] = _specs(text)
    for label, key in (("First owner", "first_owner"), ("Service history", "service_history")):
        m = re.search(label + r"\s*:?\s*(Yes|No)", text, re.I)
        st[key] = (m.group(1).lower() == "yes") if m else None
    m = re.search(r"\b(Great|Good|Fair|High)\s+price\b", text)
    st["price_rating"] = m.group(1).lower() if m else None
    st["top_condition"] = "Top condition" in text
    m = re.search(r"([A-Za-z؀-ۿ' \-]+),\s*Riyadh", text)
    st["district"] = m.group(1).strip()[-40:] if m else None
    m = re.search(r"SAR\s*([\d,]+)", text)
    st["price_detail"] = to_int(m.group(1)) if m else None
    m = re.search(r"\bAccidents\s+(No accidents|Yes\b.{0,60}?)\s+Car Health", text)
    st["accidents"] = m.group(1).strip() if m else None
    st["inspection"] = parse_inspection(soup, text)
    st["inspection_links"] = sorted({a["href"] for a in soup.find_all("a", href=True)
                                     if re.search(r"inspect|report", a["href"] + a.get_text(), re.I)})
    # reserved/booked: the page is still live but someone has put a deposit on it. The wording was not
    # seen live yet ("Reserve car" is the buy button, so it is excluded); verify when a case appears.
    st["reserved"] = bool(re.search(r"\b(?:Reserved|Booked|Reservation (?:in progress|pending)|On hold)\b", text))
    # the page description names the variant/trim: "Buy certified Ford Territory Trend Turbocharged I4 1.8 2023 for just SAR ..."
    m = re.search(r"Buy certified (.+?) for just SAR", html)
    st["variant"] = " ".join(m.group(1).split()) if m else None
    return st


def status_reject(st: dict, cfg: dict) -> str | None:
    f = cfg["filters"]
    c = f["carswitch"]
    if c["exclude_unavailable"] and st.get("unavailable"):
        return "cs_unavailable_or_sold"
    if c["exclude_self_switch"] and st.get("switch_type") == "self":
        return "cs_self_switch"
    if st.get("specs") and st["specs"] not in f["allowed_specs"]:
        return f"cs_specs_{st['specs']}"
    if c["require_service_history"] and st.get("service_history") is False:
        return "cs_no_service_history"
    if c["require_first_owner"] and st.get("first_owner") is False:
        return "cs_not_first_owner"
    return None


def card_is_model(url: str, make: str, model) -> bool:
    """True when a card's detail URL is for this make/model (listing pages mix in other models).

    Listing slugs and detail-URL slugs can differ (mg/mg5 vs mg/5) and YAML turns 3008 into an int.
    """
    m = DETAIL_RX.search(url or "")
    if not m or m.group("make") != str(make):
        return False
    got, want = m.group("model"), str(model)
    return got == want or want == str(make) + got or got == str(make) + want


def fetch(cfg: dict, catalogue: dict) -> Iterator[Listing]:
    sc = cfg["sources"]["carswitch"]
    city = cfg["search"]["city_en"]
    pmin, pmax = cfg["search"]["price_min"], cfg["search"]["price_max"]
    session = requests.Session()          # keeps the WAF cookie across pages/models
    for key, spec in catalogue["models"].items():
        make, model = spec["carswitch"]
        pmax = spec.get("price_max", cfg["search"]["price_max"])
        seen_ids: set[str] = set()
        paths = ([city] + [c for c in sc.get("nationwide_cities", []) if c != city]) if spec.get("nationwide") else [city]
        for cpath in paths:
            for page in range(1, sc["max_pages_per_model"] + 1):
                url = f"{BASE}/en/{cpath}/used-cars/{make}/{model}" + (f"?page={page}" if page > 1 else "")
                html = _get(url, sc["request_delay_sec"], session)
                if not html:
                    break
                cards = [c for c in parse_listing_page(html, None if spec.get("nationwide") else city) if c["id"] not in seen_ids]
                if not cards:
                    break
                for c in cards:
                    seen_ids.add(c["id"])
                    if not card_is_model(c["url"], make, model):
                        continue          # page also lists other models (related/fallback cars): never label them with this page's model
                    if c["price"] is not None and not (pmin <= c["price"] <= pmax):
                        continue          # skip detail fetch for out-of-band prices
                    if not c["available"] or not c["url"]:
                        continue
                    st = {}
                    dhtml = _get(c["url"], sc["request_delay_sec"], session)
                    if dhtml:
                        st = parse_detail_page(dhtml)
                    price = c["price"] or st.get("price_detail")
                    yield Listing(source="carswitch", source_id=c["id"], url=c["url"],
                                  title=c["title"] or f"{c['year']} {make} {model}",
                                  price=price, year=c["year"], mileage_km=c["mileage"],
                                  city=_url_city(c["url"]) if spec.get("nationwide") else "riyadh", model_key=key, specs=st.get("specs"),
                                  status=st)
