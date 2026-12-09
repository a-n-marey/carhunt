"""Free direct fetchers for Haraj and Syarah (no Apify, no API keys).

Haraj: one search page per model keyword, Riyadh only
  https://haraj.com.sa/search/{keyword}/city/الرياض
  Server-rendered cards: title link "/{post_id}/{slug}/", city link "/city/…",
  relative time ("قبل ساعتين", "أمس"…), price. The search page shows the newest
  ~20 ads per keyword, so run daily: the SQLite store accumulates history.
  Ads that pass model/price/age filters get their detail page fetched for the
  description Claude reviews.

Syarah (experimental): make-level pages https://syarah.com/en/autos/{make}?page=N
  parsed from embedded JSON (__NEXT_DATA__ / JSON-LD) with a tolerant walker.

Markup can change: if a source returns 0 rows, save a page to tests/fixtures/
and fix the parser (CLAUDE.md tells Claude Code to do this).
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
from html import unescape
from typing import Iterator
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

from . import haraj_api
from ..common import (ARABIC_DIGITS, Listing, ModelMatcher, norm_mileage, now_utc, to_int,
                      to_iso, year_from_text)

UA = {"User-Agent": "Mozilla/5.0 (personal car search)", "Accept-Language": "ar,en"}
POST_RX = re.compile(r"^/?(\d{8,})/")


def _get(url: str, delay: float) -> str | None:
    time.sleep(delay)
    try:
        r = requests.get(url, headers=UA, timeout=30)
    except requests.RequestException as e:
        print(f"  [fetch] {url} -> {e}")
        return None
    if r.status_code != 200:
        print(f"  [fetch] {url} -> HTTP {r.status_code}")
        return None
    return r.content.decode("utf-8", errors="replace")   # requests guesses latin-1 without a charset header


# ================================================================ Haraj
_NUM_AR = {"واحدة": 1, "واحد": 1}
_UNITS = [  # (regex, unit in hours)
    (r"دقيقت(?:ين|ان)", 2 / 60), (r"دقيقة|دقائق|دقيقه", 1 / 60),
    (r"ساعت(?:ين|ان)", 2), (r"ساعة|ساعات|ساعه", 1),
    (r"يوم(?:ين|ان)", 48), (r"يوم|أيام|ايام", 24),
    (r"أسبوع(?:ين|ان)|اسبوع(?:ين|ان)", 2 * 168), (r"أسبوع|أسابيع|اسبوع|اسابيع", 168),
    (r"شهر(?:ين|ان)", 2 * 720), (r"شهر|أشهر|اشهر|شهور", 720),
    (r"سنت(?:ين|ان)", 2 * 8760), (r"سنة|سنوات|سنه", 8760),
]


def parse_relative_ar(text: str, ref: dt.datetime | None = None) -> str | None:
    """'قبل ٣ ساعات' / 'أمس' / 'أول أمس' -> ISO UTC (approximate)."""
    ref = ref or now_utc()
    t = (text or "").translate(ARABIC_DIGITS)
    if "أول أمس" in t or "اول امس" in t:
        return (ref - dt.timedelta(days=2)).isoformat()
    if re.search(r"(?<!أول )(?<!اول )(أمس|امس)", t):
        return (ref - dt.timedelta(days=1)).isoformat()
    m = re.search(r"قبل\s+(.{0,25})", t)
    if not m:
        return None
    frag = m.group(1)
    for rx, hours in _UNITS:
        u = re.search(rx, frag)
        if u:
            n = re.search(r"(\d+)", frag[: u.start()])
            k = int(n.group(1)) if n else 1
            if re.search(r"(?:ين|ان)$", u.group(0)):
                k = 1           # dual form already encodes 2
            return (ref - dt.timedelta(hours=k * hours)).isoformat()
    return None


def _price_from(text: str, title: str) -> int | None:
    rest = (text.replace(title, " ") if title else text).translate(ARABIC_DIGITS)
    best = None
    for m in re.finditer(r"(?<![\w,])\d[\d,]{2,}(?![\w])", rest):   # standalone: not part of a username
        raw = m.group(0)
        v = to_int(raw)
        if v is None or not (1 <= v <= 5_000_000):
            continue
        if "," not in raw and 1990 <= v <= 2035:
            continue             # looks like a model year
        best = v if best is None else max(best, v)
    return best


# Haraj embeds its data in a React Router "turbo-stream": one flat JSON array in which
# dicts are {"_<key index>": <value index>}, and negative ints are null/undefined.
_STREAM_RX = re.compile(r'streamController\.enqueue\("(.*?)"\)\s*;?\s*</script>', re.S)


def _decode_stream(raw: str):
    arr = json.loads(raw)
    memo: dict[int, object] = {}

    def val(i: int):
        if i < 0:
            return None
        if i in memo:
            return memo[i]
        v = arr[i]
        if isinstance(v, list):
            memo[i] = out = []
            out.extend(val(j) if isinstance(j, int) else j for j in v)
        elif isinstance(v, dict):
            memo[i] = out = {}
            for k, j in v.items():
                out[arr[int(k[1:])]] = val(j)
        else:
            memo[i] = out = v
        return out

    return val(0)


def _find(o, key):
    if isinstance(o, dict):
        if key in o:
            yield o[key]
        for v in o.values():
            yield from _find(v, key)
    elif isinstance(o, list):
        for v in o:
            yield from _find(v, key)


def haraj_stream_posts(html: str) -> list[dict]:
    """Structured posts embedded in a Haraj search or detail page ([] if the format changed)."""
    for m in _STREAM_RX.finditer(html):
        try:
            data = _decode_stream(json.loads('"' + m.group(1) + '"'))
        except (ValueError, IndexError, KeyError):
            continue
        for posts in _find(data, "posts"):
            if isinstance(posts, dict):                      # detail page: posts.items
                posts = posts.get("items")
            if isinstance(posts, list) and posts and isinstance(posts[0], dict):
                return [p for p in posts if isinstance(p, dict) and p.get("id")]
    return []


def haraj_post_to_dict(p: dict) -> dict:
    """Flatten one embedded post into the card dict the rest of the pipeline uses.

    postDate is the original posting time; updateDate moves on every bump/edit.
    """
    car = p.get("carInfo") or {}
    text = unescape(f"{p.get('title', '')}\n{p.get('bodyTEXT', '')}")
    flags = []
    if car.get("sellOrWaiver") and car["sellOrWaiver"] != "SELL":
        flags.append(f"sell_or_waiver={car['sellOrWaiver']}")      # WAIVER = تنازل
    if car.get("Bank"):
        flags.append(f"bank={car['Bank']}")
    if car.get("carOrRelated") and car["carOrRelated"] != "CAR":
        flags.append(f"not_a_car={car['carOrRelated']}")           # parts/accessories
    path = p.get("URL", "")
    return {
        "id": path.split("/")[0] or str(p["id"]),                  # URL id, e.g. 11191827806
        "url": "https://haraj.com.sa/" + quote(path, safe="/_"),
        "title": unescape(p.get("title", "")),
        "city": p.get("city") or p.get("geoCity"),
        "posted_at": to_iso(p.get("postDate")),
        "updated_at": to_iso(p.get("updateDate")),
        "price": to_int((p.get("price") or {}).get("inputPrice")),
        "year": to_int(car.get("model")),
        "mileage_km": norm_mileage(car.get("mileage")),
        "comment_count": to_int(p.get("commentCount")) or 0,
        "seller": p.get("authorUsername"),
        "api_id": to_int(p.get("id")),
        "description": text[:3000],
        "flags": flags,
    }


def parse_haraj_search(html: str) -> list[dict]:
    posts = haraj_stream_posts(html)
    if posts:
        return [haraj_post_to_dict(p) for p in posts]
    return parse_haraj_search_html(html)           # fallback if the embedded data disappears


def parse_haraj_search_html(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    anchors: dict[str, list] = {}
    for a in soup.find_all("a", href=True):
        m = POST_RX.match(a["href"].replace("https://haraj.com.sa", ""))
        if m:
            anchors.setdefault(m.group(1), []).append(a)
    out = []
    for pid, links in anchors.items():
        title = max((a.get_text(" ", strip=True) for a in links), key=len, default="")
        # climb to the smallest container that holds only this post
        node = links[0]
        while node.parent is not None:
            ids = {POST_RX.match(x["href"].replace("https://haraj.com.sa", "")).group(1)
                   for x in node.parent.find_all("a", href=True)
                   if POST_RX.match(x["href"].replace("https://haraj.com.sa", ""))}
            if len(ids) > 1:
                break
            node = node.parent
        text = " ".join(node.get_text(" ").split())
        city_a = node.find("a", href=re.compile(r"/city/"))
        out.append({
            "id": pid,
            "url": "https://haraj.com.sa" + "/" + links[0]["href"].replace("https://haraj.com.sa", "").lstrip("/"),
            "title": title,
            "city": city_a.get_text(strip=True) if city_a else None,
            "posted_at": parse_relative_ar(text),
            "price": _price_from(text, title),
        })
    return out


_KM_RX = re.compile(r"(?:الممشى|ممشى|العداد|عداد|مقطوع|كيلو|odometer|mileage)\D{0,15}([\d٠-٩][\d٠-٩,\.]*)\s*(الف|ألف|k)?", re.I)


def _mileage_from(text: str) -> int | None:
    m = _KM_RX.search(text)
    if not m:
        return None
    km = norm_mileage(m.group(1))
    if km and m.group(2) and km < 1000:
        km *= 1000
    return km


def parse_haraj_detail(html: str) -> dict:
    """Description/price/mileage from the page's JSON-LD Product; falls back to page text."""
    soup = BeautifulSoup(html, "html.parser")
    prod = None
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            j = json.loads(s.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(j, dict) and j.get("@type") == "Product":
            prod = j
            break
    if prod:
        text = unescape(f"{prod.get('name', '')}\n{prod.get('description', '')}")
        offers = prod.get("offers") or {}
        return {"description": text[:3000], "mileage_km": _mileage_from(text),
                "price": to_int(offers.get("price")), "seller": (offers.get("seller") or {}).get("name")}
    text = " ".join(soup.get_text(" ").split())
    return {"description": text[:3000], "mileage_km": _mileage_from(text), "price": None, "seller": None}


def _haraj_cards(cfg: dict, kw: str, h: dict, nationwide: bool = False, price_max: int | None = None,
                 city: str | None = None) -> list[dict]:
    """Cards for one keyword: the GraphQL API (server-side price/date filters, paginated), else the HTML page.

    `city` overrides the configured city; `nationwide` with no city means all of KSA."""
    s = cfg["search"]
    city = city or (None if nationwide else s["city_ar"])
    if h.get("use_api", True):
        try:
            after = int((now_utc() - dt.timedelta(days=s["max_listing_age_days"])).timestamp())
            posts = haraj_api.search(kw, city, s["price_min"], price_max or s["price_max"], after,
                                     h["request_delay_sec"], h.get("max_pages_per_model", 5),
                                     h.get("hide_showrooms", False))
            if h.get("unpriced_pass") and s.get("keep_unpriced", True):
                # the server-side price filter hides most ads without a price: search again without it
                posts += haraj_api.search(kw, city, None, None, after, h["request_delay_sec"],
                                          h.get("max_pages_per_model", 5), h.get("hide_showrooms", False))
            return [haraj_post_to_dict(p) for p in posts]
        except haraj_api.HarajApiError as e:
            print(f"  [haraj] API failed for {kw!r} ({e}); falling back to the HTML page")
    html = _get(f"https://haraj.com.sa/search/{quote(kw)}" + (f"/city/{quote(city)}" if city else ""),
                h["request_delay_sec"])
    return parse_haraj_search(html) if html else []


def fetch_haraj(cfg: dict, catalogue: dict, matcher: ModelMatcher) -> Iterator[Listing]:
    h = cfg["sources"]["haraj"]
    city = cfg["search"]["city_ar"]
    pmin, pmax = cfg["search"]["price_min"], cfg["search"]["price_max"]
    seen: set[str] = set()
    for key, spec in catalogue["models"].items():
        kw = next((p for p in spec["match"] if re.search(r"[؀-ۿ]", p)), spec["match"][0])
        kws = [kw]
        if spec.get("nationwide"):      # Haraj search is fuzzy: nationwide also needs the Latin spelling
            kws += [p for p in spec["match"] if not re.search(r"[؀-ۿ]", p)][:2]
        # Haraj: nationwide models can be limited to a few cities (haraj_cities), else all of KSA
        hcities = spec.get("haraj_cities") or [None]
        for c in (c for k in kws for hc in hcities
                  for c in _haraj_cards(cfg, k, h, bool(spec.get("nationwide")), spec.get("price_max"), hc)):
            if c["id"] in seen:
                continue
            seen.add(c["id"])
            if h.get("unpriced_pass") and c["price"] and not 5000 <= c["price"] < 300000:
                c["price"] = None       # placeholder (1, 999999, 1111111) or down payment: treat as unpriced
            model = matcher.match(c["title"])
            l = Listing(source="haraj", source_id=c["id"], url=c["url"], title=c["title"],
                        price=c["price"], year=c.get("year") or year_from_text(c["title"]),
                        mileage_km=c.get("mileage_km"), city=c["city"] or ("" if spec.get("nationwide") else city), model_key=model,
                        posted_at=c["posted_at"], updated_at=c.get("updated_at"),
                        comment_count=c.get("comment_count"), seller=c.get("seller"),
                        api_id=c.get("api_id"),
                        description=c.get("description", ""), flags=c.get("flags", []))
            if "description" not in c:                 # HTML-card fallback: open the detail page
                if model and l.price and pmin <= l.price <= spec.get("price_max", pmax):
                    dhtml = _get(c["url"], h["request_delay_sec"])
                    if dhtml:
                        d = parse_haraj_detail(dhtml)
                        l.description, l.mileage_km = d["description"], d["mileage_km"]
                        l.price = d["price"] or l.price
                        l.seller = d["seller"]
                        l.year = l.year or year_from_text(d["description"])
            l.year = l.year or year_from_text(l.description)
            yield l


def attach_haraj_comments(l: Listing, delay: float) -> None:
    """Fill l.comments for an ad that already passed the hard filters."""
    if not l.comment_count or not l.api_id:
        return
    try:
        raw = haraj_api.comments(l.api_id, delay)
    except haraj_api.HarajApiError as e:
        print(f"  [haraj] comments for {l.source_id} failed: {e}")
        return
    l.comments = [{**c, "by_seller": c["user"] == l.seller} for c in raw]


# ================================================================ Syarah (experimental)
def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def _looks_like_car(d: dict) -> bool:
    keys = {k.lower() for k in d}
    has_price = any("price" in k for k in keys)
    has_year = bool(keys & {"year", "model_year", "modelyear", "manufacturing_year", "vehiclemodeldate"})
    return has_price and has_year and bool(keys & {"id", "car_id", "listing_id", "vehicleidentificationnumber"})


def _pick(d: dict, *names):
    low = {k.lower(): v for k, v in d.items()}
    for n in names:
        if n in low and low[n] not in (None, ""):
            return low[n]
    return None


def parse_syarah_page(html: str) -> list[dict]:
    """Prefer the page's window.FULL_PAGE_DATA posts; fall back to the generic JSON walker."""
    cars = _syarah_full_page_data(html)
    return cars if cars else _parse_syarah_json(html)


def _syarah_full_page_data(html: str) -> list[dict]:
    i = html.find("window.FULL_PAGE_DATA = ")
    if i < 0:
        return []
    try:
        data, _ = json.JSONDecoder().raw_decode(html[i + len("window.FULL_PAGE_DATA = "):])
    except ValueError:
        return []
    out = []
    for p in data.get("posts") or []:
        tags = {t.get("key"): t.get("text") for t in p.get("tags") or [] if isinstance(t, dict)}
        warranty = p.get("warranty_tag") or ""
        out.append({
            "id": str(p.get("id") or p.get("uniqueId")), "title": p.get("title", ""),
            "year": year_from_text(p.get("title", "")), "price": p.get("sellingprice"),
            "mileage_km": tags.get("odometer"), "city": None, "used": "used" in tags,
            "url": "https://syarah.com" + str(p.get("product_url", "")).split("#")[0],
            "description": "Syarah inspected & guaranteed" if "Inspected" in str(warranty) else "",
            "booked": bool(p.get("is_booked")), "posted_at": None,
        })
    return out


def _parse_syarah_json(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    blobs = []
    for s in soup.find_all("script"):
        if s.get("id") == "__NEXT_DATA__" or s.get("type") == "application/ld+json":
            try:
                blobs.append(json.loads(s.string or ""))
            except (json.JSONDecodeError, TypeError):
                pass
    cars, seen = [], set()
    for b in blobs:
        for d in _walk(b):
            if not _looks_like_car(d):
                continue
            cid = str(_pick(d, "id", "car_id", "listing_id", "vehicleidentificationnumber"))
            if cid in seen:
                continue
            seen.add(cid)
            price = _pick(d, "price", "cash_price", "selling_price", "final_price")
            if isinstance(price, dict):
                price = _pick(price, "price", "value", "amount")
            offers = d.get("offers")
            if price is None and isinstance(offers, dict):
                price = offers.get("price")
            city = _pick(d, "city", "city_name", "location")
            if isinstance(city, dict):
                city = _pick(city, "name", "name_en", "title")
            km = _pick(d, "mileage", "mileage_km", "kilometers", "odometer")
            if isinstance(km, dict):
                km = km.get("value")
            url = _pick(d, "url", "link", "share_link", "slug") or ""
            if url and not str(url).startswith("http"):
                url = "https://syarah.com/" + str(url).lstrip("/")
            cars.append({"id": cid, "title": str(_pick(d, "title", "name", "car_name") or ""),
                         "year": _pick(d, "year", "model_year", "modelyear", "vehiclemodeldate"),
                         "price": price, "mileage_km": km, "city": city, "url": url,
                         "posted_at": _pick(d, "created_at", "published_at", "posted_at", "date")})
    return cars


def normalise_syarah(item: dict, matcher: ModelMatcher) -> Listing:
    title = item.get("title", "")
    return Listing(source="syarah", source_id=str(item.get("id")), url=item.get("url", ""),
                   title=title, price=to_int(item.get("price")),
                   year=to_int(item.get("year")) or year_from_text(title),
                   mileage_km=norm_mileage(item.get("mileage_km")), city=item.get("city"),
                   model_key=matcher.match(title), posted_at=to_iso(item.get("posted_at")),
                   description=str(item.get("description", ""))[:1500],
                   flags=[f for f, on in (("booked", item.get("booked")),
                                          ("new_car", item.get("used") is False)) if on])


def fetch_syarah(cfg: dict, catalogue: dict, matcher: ModelMatcher) -> Iterator[Listing]:
    s = cfg["sources"]["syarah"]
    makes = sorted({m["syarah_make"] for m in catalogue["models"].values()})
    for make in makes:
        seen: set[str] = set()
        for page in range(1, s["max_pages_per_make"] + 1):
            html = _get(f"https://syarah.com/en/autos/{make}?page={page}", s["request_delay_sec"])
            if not html:
                break
            cars = [c for c in parse_syarah_page(html) if c["id"] not in seen]
            if not cars:
                if page == 1:
                    print(f"  [syarah] {make}: 0 cars parsed — markup may have changed")
                break
            for c in cars:
                seen.add(c["id"])
                yield normalise_syarah(c, matcher)
