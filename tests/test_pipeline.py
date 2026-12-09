import datetime as dt
import csv
import json
from pathlib import Path

import pytest

from carhunt import run
from carhunt.common import Listing, ModelMatcher, hard_filter, load_yaml, model_rules, norm_mileage, now_utc, to_iso, year_from_text
from carhunt.prescreen import comment_prices, hints
from carhunt.score import build_benchmarks, score
from carhunt.sources import carswitch, free_sources

FX = Path(__file__).parent / "fixtures"
CFG = load_yaml("config.yaml")
CAT = load_yaml("models.yaml")
M = ModelMatcher(CAT)
CAT_S = load_yaml("models_sedans.yaml")          # Chinese cars now live only in the sedan hunt
MS = ModelMatcher(CAT_S)


# ------------------------------------------------------------ matching
@pytest.mark.parametrize("text,key", [
    ("كيا سبورتاج بنزين 2021 GDI 1600 نظيف", "kia_sportage"),
    ("مازدا CX5 سعودى 2023", "mazda_cx5"),
    ("مازدا cx9 2020", "mazda_cx9"),
    ("تويوتا راف فور موديل 23", "toyota_rav4"),
    ("Toyota RAV 4 LE 2.0L", "toyota_rav4"),
    ("هوندا CR-V 2019 فل", "honda_crv"),
    ("لكزس RX350 2016", None),               # Lexus left out of the catalogue
    ("تويوتا فورتشنر 2020", None),          # not in the catalogue
    ("كامري 2020 رش كامل", None),            # repaint "رش" is not Toyota Rush
    ("مكينه النترا توسان سوناتا", "hyundai_tucson"),   # parts ad: matched, review step excludes
])
def test_matcher(text, key):
    assert M.match(text) == key


def test_parsers():
    assert norm_mileage(48) == 48000 and norm_mileage("120,000") == 120000
    assert year_from_text("كيا سبورتاج ٢٠٢١") == 2021
    assert year_from_text("تويوتا راف فور موديل 23") == 2023
    assert to_iso(1730000000).startswith("2024-10-27")
    assert to_iso("2026-10-01T10:00:00Z").startswith("2026-10-01T10:00:00")


# ------------------------------------------------------------ filters
def mk(**kw):
    base = dict(source="haraj", source_id="1", url="u", title="t", price=45000, year=2020,
                mileage_km=120000, city="الرياض", model_key="kia_sportage",
                posted_at=(now_utc() - dt.timedelta(days=5)).isoformat())
    base.update(kw)
    return Listing(**base)


def test_hard_filter():
    assert hard_filter(mk(), CFG) is None
    assert hard_filter(mk(price=34000), CFG) == "price_out_of_band"
    assert hard_filter(mk(price=71000), CFG) == "price_out_of_band"
    assert hard_filter(mk(city="جده"), CFG) == "not_riyadh"
    assert hard_filter(mk(model_key=None), CFG) == "not_target_suv"
    old = (now_utc() - dt.timedelta(days=75)).isoformat()
    assert hard_filter(mk(posted_at=old), CFG) == "listed_over_60_days"
    # no post date (Syarah): falls back to first_seen in our DB
    assert hard_filter(mk(posted_at=None), CFG, first_seen=old) == "listed_over_60_days"
    assert hard_filter(mk(posted_at=None), CFG, first_seen=None) is None


# ------------------------------------------------------------ CarSwitch
def test_carswitch_listing_page():
    cards = {c["id"]: c for c in carswitch.parse_listing_page((FX / "cs_list.html").read_text(), "riyadh")}
    assert cards["871118"]["price"] == 48500 and cards["871118"]["mileage"] == 129248
    assert cards["871118"]["url"].endswith("/2021/871118")
    assert cards["889242"]["available"] is False
    assert "111111" not in cards                      # Jeddah link ignored
    assert cards["999001"]["year"] == 2020             # anchor-only fallback
    assert cards["871118"]["url"].startswith("https://ksa.carswitch.com/en/riyadh/")
    # JSON-LD URLs omit /en/; without an anchor they must still get the English page
    assert cards["999002"]["url"] == "https://ksa.carswitch.com/en/riyadh/used-car/kia/sportage/2020/999002"


def test_carswitch_waf_challenge_retries_with_cookies(monkeypatch):
    class Resp:
        def __init__(self, status, text="", headers=None):
            self.status_code, self.text, self.headers = status, text, headers or {}

    class Session:
        def __init__(self):
            self.calls, self.cookies = 0, {}

        def get(self, url, headers=None, timeout=None):
            self.calls += 1
            return (Resp(202, headers={"x-amzn-waf-action": "challenge"}) if self.calls == 1
                    else Resp(200, "<html>ok</html>"))

    s = Session()
    monkeypatch.setattr(carswitch, "_browser_cookies", lambda url, delay: {"aws-waf-token": "t"})
    monkeypatch.setattr(carswitch.time, "sleep", lambda _: None)
    assert carswitch._get("https://ksa.carswitch.com/x", 0, s) == "<html>ok</html>"
    assert s.calls == 2 and s.cookies == {"aws-waf-token": "t"}


def test_carswitch_detail_status():
    ok = carswitch.parse_detail_page((FX / "cs_detail_ok.html").read_text())
    assert ok["switch_type"] == "safe" and ok["specs"] == "saudi"   # similar-car badges ignored
    assert ok["first_owner"] is True and ok["unavailable"] is False
    assert ok["inspection_links"] and ok["price_rating"] == "good"
    assert carswitch.status_reject(ok, CFG) is None

    bad = carswitch.parse_detail_page((FX / "cs_detail_bad.html").read_text())
    assert bad["unavailable"] is True and bad["switch_type"] == "self" and bad["specs"] == "american"
    assert carswitch.status_reject(bad, CFG) == "cs_unavailable_or_sold"
    bad["unavailable"] = False
    assert carswitch.status_reject(bad, CFG) == "cs_self_switch"


# ------------------------------------------------------------ Haraj / Syarah (free direct parsers)
def test_relative_time():
    ref = dt.datetime(2026, 11, 1, 12, tzinfo=dt.timezone.utc)
    p = lambda t: (ref - dt.datetime.fromisoformat(free_sources.parse_relative_ar(t, ref))).total_seconds() / 3600
    assert p("قبل ساعة واحدة") == 1 and p("قبل ساعتين") == 2 and p("قبل ٤ ساعات") == 4
    assert p("قبل ٥٩ دقيقة") == pytest.approx(59 / 60)
    assert p("أمس") == 24 and p("أول أمس") == 48
    assert p("قبل شهرين") == 1440 and p("قبل 3 أيام") == 72 and p("قبل أسبوع") == 168


def test_haraj_search_parse():
    cards = {c["id"]: c for c in free_sources.parse_haraj_search((FX / "haraj_search.html").read_text())}
    assert set(cards) == {"11191058177", "11191049524", "11191056256", "11191043850"}
    a = cards["11191058177"]
    assert a["price"] == 48000 and a["city"] == "الرياض" and a["title"].startswith("كيا سبورتاج")
    assert a["url"].startswith("https://haraj.com.sa/11191058177/")
    assert cards["11191049524"]["city"] == "جده"
    assert cards["11191056256"]["price"] == 48000          # no comma, still parsed (not a year)
    old = cards["11191043850"]["posted_at"]
    assert (now_utc() - dt.datetime.fromisoformat(old)).days >= 59


def test_haraj_detail_parse():
    d = free_sources.parse_haraj_detail((FX / "haraj_detail.html").read_text())
    assert d["mileage_km"] == 98000 and "مالك اول" in d["description"]


def test_haraj_live_search_prices_ignore_usernames():
    cards = {c["id"]: c for c in free_sources.parse_haraj_search((FX / "haraj_live_search.html").read_text())}
    assert cards["11191833225"]["price"] is None       # seller "sultan7666" is not a price
    assert cards["11191823556"]["price"] is None       # seller "fah678"
    assert cards["11191827806"]["price"] == 57000
    assert cards["11191827806"]["title"].startswith("تويوتا برادو")   # Arabic decoded, not mojibake


def test_haraj_live_detail_uses_jsonld():
    d = free_sources.parse_haraj_detail((FX / "haraj_live_detail.html").read_text())
    assert d["price"] == 57000 and d["seller"] == "seller"
    assert d["mileage_km"] == 330000
    assert "–" in d["description"] and "&ndash;" not in d["description"]   # entities unescaped
    assert len(d["description"]) < 1200   # no page chrome


def test_haraj_stream_original_vs_bump_time():
    cards = {c["id"]: c for c in free_sources.parse_haraj_search((FX / "haraj_live_bumped.html").read_text())}
    bumped = cards["11190955564"]                      # posted Oct 20, bumped Nov 1
    assert bumped["posted_at"].startswith("2026-10-20") and bumped["updated_at"].startswith("2026-11-01")
    fresh = cards["11191782573"]
    assert fresh["posted_at"] == fresh["updated_at"]
    assert bumped["comment_count"] == 2
    assert "bumped 12d" in run._bump_note(bumped["posted_at"], bumped["updated_at"])
    assert run._bump_note(fresh["posted_at"], fresh["updated_at"]) == ""


def test_haraj_stream_structured_fields():
    c = {c["id"]: c for c in free_sources.parse_haraj_search((FX / "haraj_live_search.html").read_text())}["11191827806"]
    assert c["price"] == 57000 and c["year"] == 2011 and c["mileage_km"] == 330000
    assert c["comment_count"] == 1 and "الممشى" in c["description"] and c["flags"] == []


def test_store_tracks_price_edit_and_bump(tmp_path):
    from carhunt.store import Store
    st = Store(str(tmp_path / "t.sqlite"))
    mk = lambda **kw: Listing(**{**dict(source="haraj", source_id="1", url="u", title="t", price=50000, year=2020,
                                       mileage_km=1, city="الرياض", description="d",
                                       updated_at="2026-10-01T00:00:00+00:00"), **kw})
    st.upsert(mk(), None, "r1")
    st.upsert(mk(updated_at="2026-10-05T00:00:00+00:00"), None, "r2")                       # plain bump
    st.upsert(mk(updated_at="2026-10-06T00:00:00+00:00", price=45000), None, "r3")          # price drop
    st.upsert(mk(updated_at="2026-10-07T00:00:00+00:00", price=45000, description="d2"), None, "r4")   # edit
    assert [(c["seen_at"], c["kind"]) for c in st.changes_for("haraj", "1")] == [
        ("r2", "bumped"), ("r3", "price"), ("r4", "edited")]


def test_syarah_parse():
    cars = free_sources.parse_syarah_page((FX / "syarah_page.html").read_text())
    by = {c["id"]: free_sources.normalise_syarah(c, M) for c in cars}
    assert set(by) == {"309552", "309553"}                 # metadata dict ignored
    t = by["309552"]
    assert (t.model_key, t.year, t.price, t.mileage_km, t.city) == ("hyundai_tucson", 2020, 55000, 88000, "Riyadh")
    assert t.url.startswith("https://syarah.com/en/cardetail/")
    k = by["309553"]
    assert (k.model_key, k.year, k.price, k.mileage_km, k.city) == ("kia_sportage", 2019, 43500, 120000, "Jeddah")


def test_hints():
    assert "accident" in hints("سبورتاج مصدوم", "", 40000)
    assert "import_spec" in hints("توسان وارد كوري", "", 40000)
    assert "placeholder_price" in hints("x", "", 1)


# ------------------------------------------------------------ scoring
def test_score():
    rows = [{"model_key": "kia_sportage", "year": 2020, "mileage_km": k, "price": p}
            for p, k in [(48000, 100000), (50000, 110000), (52000, 90000), (47000, 130000), (55000, 60000)]]
    b = build_benchmarks(rows)
    s = score({"model_key": "kia_sportage", "year": 2020, "mileage_km": 100000, "price": 43000}, b)
    assert s["basis"] == "model+year" and s["deal_pct"] > 10
    s2 = score({"model_key": "kia_sportage", "year": 2021, "mileage_km": None, "price": 50000}, b)
    assert s2["basis"].startswith("model-wide")


# ------------------------------------------------------------ end to end (sources mocked)
def test_end_to_end(tmp_path, monkeypatch):
    import carhunt.run as run
    from carhunt import common, store

    for mod in (common, run, store):
        monkeypatch.setattr(mod, "ROOT", tmp_path)
    (tmp_path / "data").mkdir()
    recent = (now_utc() - dt.timedelta(days=3)).isoformat()
    old = (now_utc() - dt.timedelta(days=90)).isoformat()
    cs_good = Listing("carswitch", "871118", "https://cs/871118", "2021 Kia Sportage", 48500, 2021, 129248,
                      "riyadh", "kia_sportage", status={"switch_type": "safe", "specs": "saudi"})
    cs_self = Listing("carswitch", "2", "https://cs/2", "2020 Tucson", 45000, 2020, 100000, "riyadh",
                      "hyundai_tucson", status={"switch_type": "self", "specs": "saudi"})
    def H(i, title, desc, price, year, km, posted):
        return Listing("haraj", str(i), f"https://haraj.com.sa/{i}/", title, price, year, km,
                       "الرياض", M.match(title), posted, description=desc)
    hj = [H(10, "سبورتاج 2021 دبل 2.0L", "سعودي نظيف", 48000, 2021, 110000, recent),
          H(11, "سبورتاج 2020 مصدوم", "صدمة امامية", 38000, 2020, 140000, recent),
          H(12, "توسان 2019", "", 42000, 2019, 150000, old),            # >60 days
          H(13, "راف فور 2026 جديد", "", 126500, 2026, 0, recent),       # out of band (benchmark only)
          H(14, "فورتشنر 2019", "", 55000, 2019, 160000, recent)]        # not in the catalogue
    monkeypatch.setattr(run.carswitch, "fetch", lambda cfg, cat: iter([cs_good, cs_self]))
    monkeypatch.setattr(run.free_sources, "fetch_haraj", lambda cfg, cat, m: iter(hj))
    cfg = dict(CFG)
    run.cmd_fetch(cfg, CAT, ["carswitch", "haraj"])

    q = [json.loads(x) for x in (tmp_path / "data/review_queue.jsonl").read_text().splitlines()]
    assert {x["source_id"] for x in q} == {"10", "11", "871118"}      # CarSwitch is reviewed too (self switch is not)
    assert "accident" in next(x for x in q if x["source_id"] == "11")["hints"]

    # Claude's review decisions
    (tmp_path / "data/review_decisions.jsonl").write_text(
        json.dumps({"source": "haraj", "source_id": "10", "decision": "keep", "reasons": [], "notes": "Saudi spec"}) + "\n" +
        json.dumps({"source": "haraj", "source_id": "11", "decision": "exclude", "reasons": ["accident"], "notes": ""}) + "\n" +
        json.dumps({"source": "carswitch", "source_id": "871118", "decision": "keep", "reasons": [], "notes": "Saudi",
                    "inspection_note": "Clean, 2 light panel notes"}) + "\n")
    (tmp_path / "data/shortlist.json").write_text(json.dumps(["haraj:10"]))
    run.cmd_report(cfg, CAT)
    md = (tmp_path / "data/report.md").read_text()
    assert "**2 cars**" in md and "871118" in md and "haraj" in md
    assert "Tucson" not in md and "2020 مصدوم" not in md
    rows = {r["id"]: r for r in csv.DictReader(open(tmp_path / "data/report.csv", encoding="utf-8-sig"))}
    assert set(rows) == {"10", "871118"}
    assert rows["10"]["interaction"] == "Short list" and rows["871118"]["interaction"] == ""
    assert rows["10"]["run_status"] == "New" and rows["10"]["run_day"] == now_utc().date().isoformat()
    assert rows["871118"]["inspection_comment"] == "Clean, 2 light panel notes"
    diff = json.loads((tmp_path / "data/sheet_diff.json").read_text())
    assert len(diff["new"]) == 2 and diff["changed"] == []
    run.cmd_synced()

    # second run: haraj id 10 disappears -> "probably sold"
    monkeypatch.setattr(run, "now_utc", lambda: now_utc() + dt.timedelta(seconds=5))
    monkeypatch.setattr(run.free_sources, "fetch_haraj", lambda cfg, cat, m: iter(hj[1:]))
    cs_reserved = Listing("carswitch", "871118", "https://cs/871118", "2021 Kia Sportage", 47000, 2021, 129248,
                          "riyadh", "kia_sportage", status={"switch_type": "safe", "specs": "saudi", "reserved": True})
    monkeypatch.setattr(run.carswitch, "fetch", lambda cfg, cat: iter([cs_reserved]))
    run.cmd_fetch(cfg, CAT, ["carswitch", "haraj"])
    run.cmd_report(cfg, CAT)
    md2 = (tmp_path / "data/report.md").read_text()
    assert "probably sold" in md2 and "kia_sportage" in md2.split("probably sold")[1]
    # the vanished car stays in the sheet data with a note; the reserved/cheaper one shows what changed
    rows = {r["id"]: r for r in csv.DictReader(open(tmp_path / "data/report.csv", encoding="utf-8-sig"))}
    assert rows["10"]["run_status"].startswith("Removed") and rows["10"]["interaction"] == "Short list"
    assert "Now reserved" in rows["871118"]["run_status"] and "Price 48,500→47,000" in rows["871118"]["run_status"]
    assert rows["871118"]["reserved"] == "yes"
    diff = json.loads((tmp_path / "data/sheet_diff.json").read_text())
    assert diff["new"] == [] and {c["key"] for c in diff["changed"]} == {"haraj:10", "carswitch:871118"}
    assert all("interaction" not in c["fields"] for c in diff["changed"])     # the user's column is never rewritten


def test_comment_prices_only_from_seller():
    cs = [{"body": "كم السعر", "by_seller": False},
          {"body": "السعر 45 الف", "by_seller": True},
          {"body": "آخر سعر 43,500 ريال", "by_seller": True},
          {"body": "عندي 40000", "by_seller": False},
          {"body": "موديل 2019 ممشى 120", "by_seller": True}]
    assert comment_prices(cs) == [45000, 43500]


def test_unpriced_ad_queued_with_comments_and_price_from_decision(tmp_path, monkeypatch):
    cfg = json.loads(json.dumps(CFG))
    cfg["paths"]["db"] = str(tmp_path / "t.sqlite")
    monkeypatch.setattr(run, "ROOT", tmp_path)
    (tmp_path / "data").mkdir()
    l = Listing("haraj", "9", "https://haraj.com.sa/9/", "برادو 2012", None, 2012, 90000, "الرياض",
                model_key="hyundai_tucson", posted_at=now_utc().isoformat(), comment_count=2, api_id=9, seller="s")
    def fake(l, delay):
        l.comments = [{"body": "كم السعر", "by_seller": False}, {"body": "السعر 48 الف", "by_seller": True}]
    monkeypatch.setattr(run.free_sources, "attach_haraj_comments", fake)
    monkeypatch.setattr(run.free_sources, "fetch_haraj", lambda c, k, m: iter([l]))
    cfg["sources"]["carswitch"]["enabled"] = cfg["sources"]["syarah"]["enabled"] = False
    run.cmd_fetch(cfg, CAT, ["haraj"])
    q = [json.loads(x) for x in (tmp_path / "data/review_queue.jsonl").read_text().splitlines()]
    assert q[0]["price"] is None                                    # code never guesses the price
    assert q[0]["comment_prices"] == [48000]                       # candidate numbers only
    assert q[0]["comments"] == ["كم السعر", "SELLER: السعر 48 الف"]
    # Claude reads the comments and states the price in its decision; the report uses it
    (tmp_path / "data/review_decisions.jsonl").write_text(json.dumps(
        {"source": "haraj", "source_id": "9", "decision": "keep", "reasons": [], "price": 48000,
         "notes": "price from comment"}) + "\n")
    run.cmd_report(cfg, CAT)
    assert "48,000" in (tmp_path / cfg["paths"]["report"]).read_text()


def test_chinese_rule_applies_to_models_tagged_chinese():
    base_cfg = {**CFG, "search": {**CFG["search"], "chinese": {"price_max": 45000, "max_age_years": 3}}}
    cfg = {**base_cfg, "model_rules": model_rules(base_cfg, CAT_S)}
    yr = now_utc().year
    base = dict(source="haraj", source_id="1", url="u", title="t", price=42000, year=yr - 1, mileage_km=30000,
                city="الرياض", posted_at=now_utc().isoformat())
    for model in ("changan_eado", "mg_5"):            # the Chinese cars left in the sedan catalogue
        assert hard_filter(Listing(**base, model_key=model), cfg) is None
        assert hard_filter(Listing(**{**base, "price": 50000}, model_key=model), cfg) == "price_out_of_band"
        assert hard_filter(Listing(**{**base, "year": yr - 4}, model_key=model), cfg) == "too_old"
        assert hard_filter(Listing(**{**base, "year": None}, model_key=model), cfg) == "no_year"
    # non-Chinese keep the general band and the general year floor
    assert hard_filter(Listing(**{**base, "price": 50000, "year": 2016}, model_key="hyundai_tucson"), cfg) is None


@pytest.mark.parametrize("text,key", [
    ("Changan Eado 2023", "changan_eado"),
    ("ام جي 5 موديل 2024", "mg_5"), ("MG6 2023", "mg_6"),
])
def test_chinese_sedan_matching(text, key):
    assert MS.match(text) == key


def test_no_chinese_cars_in_suv_catalogue():
    assert not [k for k, v in CAT["models"].items() if v.get("origin") == "chinese"]


def test_unpriced_ads_are_kept_for_review():
    base = dict(source="haraj", source_id="1", url="u", title="t", year=2020, mileage_km=1, city="الرياض",
                model_key="kia_sportage", posted_at=now_utc().isoformat())
    assert hard_filter(Listing(**base, price=None), CFG) is None
    assert hard_filter(Listing(**base, price=None), {**CFG, "search": {**CFG["search"], "keep_unpriced": False}}) == "no_price"
    assert hard_filter(Listing(**base, price=90000), CFG) == "price_out_of_band"    # a stated price still filters


def test_syarah_live_full_page_data():
    cars = free_sources.parse_syarah_page((FX / "syarah_live.html").read_text())
    assert len(cars) == 8
    c = cars[0]
    assert c["id"] == "322501" and c["price"] == "117,500" and c["year"] == 2024
    assert c["url"] == "https://syarah.com/en/cardetail/toyota-fortuner-used-322501"
    l = free_sources.normalise_syarah(c, M)
    assert l.mileage_km == 53022 and l.price == 117500 and l.model_key is None     # not in the catalogue


def test_read_jsonl_survives_unicode_line_separators(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "ROOT", tmp_path)
    (tmp_path / "q.jsonl").write_text(json.dumps({"d": "a\u2028b\x85c"}, ensure_ascii=False) + "\n" +
                                      json.dumps({"d": "x"}) + "\n", encoding="utf-8")
    assert run._read_jsonl("q.jsonl") == [{"d": "a\u2028b\x85c"}, {"d": "x"}]


def test_price_change_is_a_difference():
    assert run._price_change(45000, 50000) == -5000
    assert run._price_change(50000, 50000) == 0
    assert run._price_change(None, 50000) is None and run._price_change(45000, None) is None


def test_syarah_inspection_summary():
    from carhunt.sources import syarah_report
    insp = json.loads((FX / "syarah_inspection.json").read_text())["data"]["inspection"]
    s = syarah_report.summarize(insp)
    assert s["points_checked"] == 151 and s["chassis"] == "LSJA36E37RZ105241"
    assert s["mech_notes"] == ["Interior: Gear Shift (scratch)"]
    assert s["repaired"] == ["Rear Fender", "Rear Door"] and "Front Bumper" in s["painted"]
    assert len(s["body_notes"]) == 11 and s["report_date"] == "2026/10/04"
    line = syarah_report.one_line(s)
    assert "151 pts" in line and "Gear Shift" in line and "Rear Fender" in line
    assert syarah_report.one_line({}) == ""


def test_syarah_full_report_and_markdown():
    from carhunt.sources import syarah_report
    raw = json.loads((FX / "syarah_inspection.json").read_text())["data"]["inspection"]
    f = syarah_report.full(raw)
    assert f["points_checked"] == 151 and len(f["mech"]) == 11
    assert sum(len(c["checks"]) for c in f["mech"]) == 151
    assert sum(len(side["parts"]) for side in f["body"]) == 11
    photos = [u for side in f["body"] for p in side["parts"] for u in p["photos"]]
    assert len(photos) == 19 and all(u.startswith("https://cdn.syarah.com/") for u in photos)
    md = syarah_report.to_markdown(f, title="2020 Hyundai Tucson", url="https://syarah.com/x")
    assert "2020 Hyundai Tucson" in md and "151 checks" in md
    assert "Interior · Gear Shift" in md and "Rear Fender" in md and "[photo 1](" in md
    assert syarah_report.full({})["points_checked"] == 0
    assert syarah_report.to_markdown({"report_date": "", "points_checked": 0, "mech": [], "body": []}) \
        .startswith("# Syarah inspection")


def test_carswitch_detail_inspection_accidents_and_specs():
    ins = carswitch.parse_detail_page((FX / "cs_detail_live_inspected.html").read_text())
    assert ins["specs"] == "saudi" and ins["accidents"].startswith("Yes - minor only")
    i = ins["inspection"]
    assert i["points"] == 60 and i["date"] == "Jun 29, 2026"
    body = next(s for s in i["sections"] if s["name"] == "Car Body")
    assert body["ok"] == 4 and body["imperfections"] == 12 and "Left Fender" in body["flagged"]
    assert "Engine oil leak free" in i["flagged"]
    line = carswitch.inspection_line(ins)
    assert "60 pts" in line and "Car Body 12" in line and "accidents: Yes - minor only" in line
    assert ins["reserved"] is False
    # "Specs Korean" (detail grid) / Non-GCC badge: used to come back None and slip past the spec filter
    kr = carswitch.parse_detail_page((FX / "cs_detail_live_noncgc.html").read_text())
    assert kr["specs"] == "korean" and kr["accidents"] == "No accidents"
    assert carswitch.status_reject(kr, CFG) == "cs_specs_korean"
    assert carswitch._specs("Non-GCC Base Option") == "non-gcc"
    assert carswitch.parse_detail_page("<html><body>Reserved for another buyer</body></html>")["reserved"] is True


def test_listing_state_reserved_from_carswitch_badge_or_syarah_booked():
    from carhunt.store import listing_state
    assert listing_state({"status": {}, "flags": []}) == "available"
    assert listing_state({"status": {"reserved": True}, "flags": []}) == "reserved"
    assert listing_state({"status": {}, "flags": ["booked"]}) == "reserved"
    assert listing_state({"status": {"unavailable": True, "reserved": True}, "flags": []}) == "unavailable"


def test_per_model_min_year_rule():
    cat = {"models": {"kia_sportage": {"min_year": 2019}}}
    cfg = load_yaml("config.yaml")
    cfg["model_rules"] = model_rules(cfg, cat)
    def mk(y):
        return Listing(source="haraj", source_id="1", url="u", title="t", model_key="kia_sportage", year=y, price=50000, mileage_km=80000, city="Riyadh")
    assert hard_filter(mk(2018), cfg) == "too_old"
    assert hard_filter(mk(2019), cfg) != "too_old"


def test_per_model_price_ceiling_rule():
    cat = {"models": {"toyota_rav4": {"price_max": 75000}}}
    cfg = load_yaml("config.yaml")
    cfg["model_rules"] = model_rules(cfg, cat)
    def mk(price):
        return Listing(source="haraj", source_id="1", url="u", title="t", model_key="toyota_rav4", year=2021, price=price, mileage_km=80000, city="Riyadh")
    assert hard_filter(mk(70000), cfg) is None
    assert hard_filter(mk(80000), cfg) == "price_out_of_band"


def test_carswitch_card_must_match_page_model():
    from carhunt.sources.carswitch import card_is_model
    u = "https://ksa.carswitch.com/en/riyadh/used-car/hyundai/creta/2021/910579"
    assert card_is_model(u, "hyundai", "creta")
    assert not card_is_model(u, "toyota", "corolla-cross")
    assert not card_is_model("", "hyundai", "creta")


def test_card_is_model_handles_int_and_mg_slugs():
    from carhunt.sources.carswitch import card_is_model
    assert card_is_model("https://ksa.carswitch.com/en/riyadh/used-car/peugeot/3008/2018/827693", "peugeot", 3008)
    assert card_is_model("https://ksa.carswitch.com/en/riyadh/used-car/mg/5/2025/905531", "mg", "mg5")
    assert not card_is_model("https://ksa.carswitch.com/en/riyadh/used-car/mg/6/2025/905531", "mg", "mg5")


def test_sedan_profile_is_separate_and_loads():
    from carhunt.common import load_profile
    cfg, cat = load_profile("sedans")
    assert cfg["data_dir"] == "data/sedans" and cfg["paths"]["db"] == "data/sedans/carhunt.sqlite"
    assert cfg["paths"]["review_decisions"] == "data/sedans/review_decisions.jsonl"
    assert cfg["search"]["price_max"] == 60000 and cfg["search"]["min_year"] == 2016   # merged over config.yaml
    assert all(spec.get("body") == "sedan" for spec in cat["models"].values())
    suv_cfg, suv_cat = load_profile("")
    assert suv_cfg["paths"]["db"] == "data/carhunt.sqlite"
    assert not set(cat["models"]) & {k for k, v in suv_cat["models"].items() if v.get("body") != "sedan"}   # no SUV in the sedan list
    with pytest.raises(SystemExit):
        load_profile("nope")


def test_sedan_matching_and_corolla_cross_excluded():
    m = ModelMatcher(load_yaml("models_sedans.yaml"))
    for t, k in [("تويوتا كامري 2019", "toyota_camry"), ("Toyota Corolla 2018", "toyota_corolla"),
                 ("هيونداي النترا 2020", "hyundai_elantra"), ("اكورد 2017 فل", "honda_accord"), ("مازدا 3 2019", "mazda_3")]:
        assert m.match(t) == k
    assert m.match("كورولا كروس 2022") is None and m.match("Toyota Corolla Cross 2022") is None


def test_requeue_rebuilds_queue_from_database(tmp_path, monkeypatch):
    cfg = json.loads(json.dumps(CFG))
    cfg["paths"]["db"] = str(tmp_path / "t.sqlite")
    cfg["paths"]["review_queue"] = "q.jsonl"
    cfg["paths"]["review_decisions"] = "d.jsonl"
    monkeypatch.setattr(run, "ROOT", tmp_path)
    store = run.Store(cfg["paths"]["db"])
    run_at = now_utc().replace(microsecond=0).isoformat()
    l = Listing("haraj", "5", "https://haraj.com.sa/5/", "كامري 2020", 45000, 2020, 90000, "الرياض",
                model_key="kia_sportage", posted_at=run_at)
    store.upsert(l, None, run_at)
    store.log_run("haraj", 1, run_at)
    store.commit()
    run.cmd_requeue(cfg, CAT, ["haraj"])
    q = [json.loads(x) for x in (tmp_path / "q.jsonl").read_text().splitlines()]
    assert [x["source_id"] for x in q] == ["5"] and q[0]["price"] == 45000
    (tmp_path / "d.jsonl").write_text(json.dumps({"source": "haraj", "source_id": "5", "decision": "keep"}) + "\n")
    run.cmd_requeue(cfg, CAT, ["haraj"])
    assert (tmp_path / "q.jsonl").read_text() == ""          # reviewed ads are not queued again


def test_new_car_rule_and_tightened_sedan_filters():
    from carhunt.common import load_profile
    cfg, cat = load_profile("sedans")
    cfg["model_rules"] = model_rules(cfg, cat)
    base = dict(source="haraj", source_id="1", url="u", title="t", city="الرياض", posted_at=now_utc().isoformat(),
                model_key="toyota_camry", price=45000)
    assert hard_filter(Listing(**base, year=2026, mileage_km=0), cfg) == "new_car"
    assert hard_filter(Listing(**base, year=2026, mileage_km=None), cfg) == "new_car"
    assert hard_filter(Listing(**base, year=2025, mileage_km=54000), cfg) is None            # genuinely used
    assert hard_filter(Listing(**{**base, "source": "carswitch"}, year=2026, mileage_km=500), cfg) is None
    assert hard_filter(Listing(**base, year=2020, mileage_km=210000), cfg) == "mileage_too_high"
    assert hard_filter(Listing(**base, year=2015, mileage_km=90000), cfg) == "too_old"


def test_haraj_page_is_live():
    from carhunt.sources.haraj_api import page_is_live
    live = 'x bodyTEXT\\",\\"للبيع فورد تيريتوري 2024\\nماشي 109.000\\",\\"bodyHTML\\",\\"\\" y'
    gone = 'x bodyTEXT\\",\\"  \\",\\"bodyHTML\\",\\"\\",\\"thumbURL\\" y'
    assert page_is_live(live) is True
    assert page_is_live(gone) is False
    assert page_is_live("<html>no body field</html>") is None


def test_haraj_page_sold_in_title():
    from carhunt.sources.haraj_api import page_is_live
    body = 'bodyTEXT\\",\\"نص الاعلان\\",\\"bodyHTML\\",\\"\\"'
    assert page_is_live("<title>كيا سبورتاج 2021 تم البيع والله يبارك | موقع حراج</title>" + body) is False
    assert page_is_live("<title>كيا سبورتاج 2021 | موقع حراج</title>" + body) is True


# ------------------------------------------------------------ trim
def test_trim_detection():
    from carhunt.trim import detect
    assert detect("ford_territory", "فورد تريتوري فل تيتانيوم سعودي") == (2, "Titanium")
    assert detect("ford_territory", "فورد تريتوري ( تريند ) 2023 نص فل") == (1, "Trend")
    assert detect("ford_territory", "Ford Territory Trend Turbocharged I4 1.8 2023") == (1, "Trend")
    assert detect("mazda_cx5", "مازدا CX5 سجنتشر 2021")[0] == 2
    assert detect("hyundai_tucson", "توسان نص فل 2017") == (1, "half-full")
    assert detect("kia_sportage", "كيا سبورتاج دبل مكينه كبيرة فل") == (2, "full")
    assert detect("nissan_xtrail", "اكس تريل 2018") == (None, "")


def test_score_uses_trim():
    # same model/year, three Titaniums priced 80k and three Ambientes priced 62k
    rows = ([{"model_key": "ford_territory", "year": 2023, "mileage_km": 50000, "price": 80000, "tier": 2}] * 3
            + [{"model_key": "ford_territory", "year": 2023, "mileage_km": 50000, "price": 62000, "tier": 0}] * 3)
    b = build_benchmarks(rows)
    top = score({"model_key": "ford_territory", "year": 2023, "mileage_km": 50000, "price": 78000, "tier": 2}, b)
    base = score({"model_key": "ford_territory", "year": 2023, "mileage_km": 50000, "price": 78000, "tier": 0}, b)
    assert top["basis"] == "model+year+trim" and top["deal_pct"] > 0          # fair for a Titanium
    assert base["deal_pct"] < -20                                             # absurd for an Ambiente


def test_cx5_profile_year_window_and_unpriced():
    cfg = {**CFG, "search": {**CFG["search"], "min_year": 2019, "max_year": 2024, "keep_unpriced": True}}
    def car(year):
        return Listing(source="haraj", source_id="1", url="", title="cx5", price=None, year=year,
                       mileage_km=None, city="الرياض", model_key="mazda_cx5")
    assert hard_filter(car(2025), {**cfg, "search": {**cfg["search"], "new_car": None}}) == "too_new"
    assert hard_filter(car(2018), cfg) == "too_old"
    assert hard_filter(car(2022), cfg) is None
    assert hard_filter(car(None), cfg) is None


def test_haraj_contact_parsing():
    from carhunt import contact
    ok = {"data": {"postContact": {"contactText": "966500000000", "contactMobile": "+966500000000"}}}
    assert contact.parse_contact(ok) == "+966500000000"
    assert contact.parse_contact({"data": {"postContact": {"contactText": "0500000000", "contactMobile": ""}}}) == "+966500000000"
    assert contact.parse_contact({"data": {"postContact": None}}) is None
    with pytest.raises(contact.ContactError):
        contact.parse_contact({"data": {"postContact": {"contactText": "يجب تسجيل الدخول للتواصل", "contactMobile": ""}}})
    assert contact.ad_id("https://haraj.com.sa/11191592652/x/") == contact.ad_id("haraj:11191592652") == "11191592652"
    with pytest.raises(contact.ContactError):
        contact.fetch_contacts([str(11191592652 + i) for i in range(contact.MAX_PER_RUN + 1)])
