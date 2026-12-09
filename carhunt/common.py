"""Shared helpers: config, model matching, normalisation, filters."""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def load_yaml(name: str) -> dict:
    with open(ROOT / name, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_profile(profile: str = "") -> tuple[dict, dict]:
    """(config, catalogue) for the default SUV hunt, or for a profile such as "sedans".

    A profile has its own catalogue `models_<profile>.yaml`, optional overrides in `config_<profile>.yaml`
    (merged over config.yaml) and keeps everything under `data/<profile>/`, so its database, review queue,
    decisions, report and sheet never mix with the SUV hunt.
    """
    cfg = load_yaml("config.yaml")
    if not profile:
        cfg["data_dir"] = "data"
        return cfg, load_yaml("models.yaml")
    if not (ROOT / f"models_{profile}.yaml").exists():
        raise SystemExit(f"unknown profile {profile!r}: models_{profile}.yaml not found")
    if (ROOT / f"config_{profile}.yaml").exists():
        cfg = _merge(cfg, load_yaml(f"config_{profile}.yaml"))
    cfg["data_dir"] = f"data/{profile}"
    cfg["paths"] = {k: v.replace("data/", f"data/{profile}/", 1) for k, v in cfg["paths"].items()}
    (ROOT / cfg["data_dir"]).mkdir(parents=True, exist_ok=True)
    return cfg, load_yaml(f"models_{profile}.yaml")


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


@dataclass
class Listing:
    source: str                    # carswitch | haraj | syarah
    source_id: str
    url: str
    title: str
    price: int | None
    year: int | None
    mileage_km: int | None
    city: str | None
    model_key: str | None = None
    posted_at: str | None = None   # ISO UTC when known (original post time, not bump time)
    updated_at: str | None = None  # ISO UTC of last bump/edit when the source exposes it
    comment_count: int | None = None
    api_id: int | None = None      # source's internal numeric id (Haraj comments API)
    comments: list[dict] = field(default_factory=list)   # [{user, body, date, is_reply, by_seller}]
    specs: str | None = None       # saudi / gcc / american / ...
    description: str = ""
    seller: str | None = None
    flags: list[str] = field(default_factory=list)   # informational
    status: dict[str, Any] = field(default_factory=dict)  # source-specific status (CarSwitch)

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------- parsing helpers
def to_int(v: Any) -> int | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).translate(ARABIC_DIGITS)
    s = re.sub(r"[^\d.]", "", s)
    if not s:
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def norm_mileage(v: Any) -> int | None:
    """Haraj sometimes reports mileage in thousands (48 -> 48,000 km)."""
    km = to_int(v)
    if km is None:
        return None
    if 0 < km < 1000:
        km *= 1000
    return km


def to_iso(v: Any) -> str | None:
    """Accept unix seconds/ms or ISO strings."""
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
        n = float(v)
        if n > 1e12:
            n /= 1000
        return dt.datetime.fromtimestamp(n, dt.timezone.utc).isoformat()
    try:
        d = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(dt.timezone.utc).isoformat()
    except ValueError:
        return None


def year_from_text(text: str) -> int | None:
    text = (text or "").translate(ARABIC_DIGITS)
    for m in re.finditer(r"(?<!\d)(20[0-3]\d|19[89]\d)(?!\d)", text):
        y = int(m.group(1))
        if 1990 <= y <= now_utc().year + 1:
            return y
    m = re.search(r"(?:موديل|م)\s*(\d{2})(?!\d)", text)   # "موديل 23"
    if m:
        return 2000 + int(m.group(1))
    return None


# ---------------------------------------------------------------- model matching
class ModelMatcher:
    def __init__(self, catalogue: dict):
        self.exclude = [k.lower() for k in catalogue.get("exclude_keywords", [])]
        self.patterns: list[tuple[int, str, re.Pattern]] = []
        for key, spec in catalogue["models"].items():
            for p in spec.get("match", []):
                p_low = p.lower()
                # short or ASCII tokens need word boundaries ("rx" must not hit "rx5")
                if re.fullmatch(r"[a-z0-9\- ]+", p_low) or len(p_low) <= 3:
                    rx = re.compile(r"(?<![\w؀-ۿ])" + re.escape(p_low) + r"(?![\w؀-ۿ])")
                else:
                    rx = re.compile(re.escape(p_low))
                self.patterns.append((len(p_low), key, rx))
        self.patterns.sort(key=lambda t: -t[0])   # longest (most specific) first

    def is_excluded(self, text: str) -> bool:
        t = (text or "").lower()
        return any(x in t for x in self.exclude)

    def match(self, text: str) -> str | None:
        t = (text or "").lower()
        if self.is_excluded(t):
            return None
        for _, key, rx in self.patterns:
            if rx.search(t):
                return key
        return None


# ---------------------------------------------------------------- hard filters
def hard_filter(l: Listing, cfg: dict, first_seen: str | None = None) -> str | None:
    """Return a rejection reason, or None if the listing passes."""
    s = cfg["search"]
    if l.model_key is None:
        return "not_target_suv"
    rule = (cfg.get("model_rules") or {}).get(l.model_key, {})     # e.g. Chinese: tighter cap + newer
    if l.price is None:
        if not s.get("keep_unpriced", True):
            return "no_price"            # otherwise unpriced ads go to review (price is often in a comment)
    elif not (s["price_min"] <= l.price <= rule.get("price_max", s["price_max"])):
        return "price_out_of_band"
    if "min_year" in rule and l.year is not None and l.year < rule["min_year"]:
        return "too_old"
    if "max_age_years" in rule:
        if l.year is None:
            return "no_year"
        if l.year < now_utc().year - rule["max_age_years"]:
            return "too_old"
    nc = s.get("new_car")                    # brand-new dealer stock (Haraj/Syarah): year this new and ~0 km or no km
    if nc and l.source != "carswitch" and l.year and l.year >= nc["min_year"] \
            and (l.mileage_km is None or l.mileage_km <= nc["max_km"]):
        return "new_car"
    if l.city is not None and not rule.get("nationwide"):
        c = l.city.lower()
        if not any(a in c for a in s["city_aliases"]):
            return "not_riyadh"
    if l.year is not None and l.year < s["min_year"]:
        return "too_old"
    if s.get("max_year") and l.year is not None and l.year > s["max_year"]:
        return "too_new"
    if l.mileage_km is not None and l.mileage_km > s["max_mileage_km"]:
        return "mileage_too_high"
    ref = l.posted_at or first_seen
    if ref:
        age = (now_utc() - dt.datetime.fromisoformat(ref)).days
        if age > s["max_listing_age_days"]:
            return "listed_over_60_days"
    return None


def model_rules(cfg: dict, catalogue: dict) -> dict[str, dict]:
    """Per-model filter overrides keyed by model_key (currently: origin-based rules from config)."""
    rules = {}
    for key, spec in catalogue["models"].items():
        if spec.get("origin") and cfg["search"].get(spec["origin"]):
            rules[key] = dict(cfg["search"][spec["origin"]])
        if spec.get("min_year"):                      # per-model year floor from models.yaml
            rules.setdefault(key, {})["min_year"] = spec["min_year"]
        if spec.get("nationwide"):
            rules.setdefault(key, {})["nationwide"] = True
        if spec.get("price_max"):                     # per-model price ceiling (may be above the general band)
            rules.setdefault(key, {})["price_max"] = spec["price_max"]
    return rules
