"""Trim level from an ad's title and text.

Ads say it in many ways: model-specific names (Territory Ambiente / Trend / Titanium, CX-5 GT / Signature) and the generic
Gulf grades (ستاندر = base, نص فل = half-full, فل / فل كامل = full). Returns (tier, label): tier 0 base, 1 mid, 2 top,
or (None, "") when the ad does not say. Used by score.py so a Titanium is compared with Titaniums, not with Ambientes.
"""
from __future__ import annotations

import json
import re

_AR = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي", "ـ": ""})
_DIAC = re.compile(r"[ً-ٟ]")


def norm(text: str) -> str:
    return _DIAC.sub("", (text or "").lower().translate(_AR))


def _rx(words: list[str]) -> re.Pattern:
    parts = []
    for w in words:
        w = re.escape(norm(w))
        parts.append(rf"(?<![a-z0-9]){w}(?![a-z0-9])" if re.fullmatch(r"[a-z0-9\\ \-+]+", w.replace("\\", "")) else w)
    return re.compile("|".join(parts))


# (tier, label, keywords), highest tier first
_SPECIFIC = {
    "ford_territory": [(2, "Titanium", ["titanium", "تيتانيوم", "تيتانيم"]),
                       (1, "Trend", ["trend", "ترند", "تريند", "تيرند"]),
                       (0, "Ambiente", ["ambiente", "امبيانتي", "امبيانتى", "امبينتي", "اميبانتي"])],
    "mazda_cx5": [(2, "Signature", ["signature", "سجنتشر", "سيجنتشر", "سجناتشر", "سيجناتشر", "سجنتشير", "سيجنتشير"]),
                  (1, "GT", ["gt", "جي تي"]),
                  (0, "Touring", ["touring", "تورنج", "تورينج", "ستاندرد"])],
    "mazda_cx9": [(2, "Signature", ["signature", "سجنتشر", "سيجنتشر", "سجناتشر", "سيجناتشر"]),
                  (1, "GT", ["gt", "gtx"]),
                  (0, "Touring", ["touring", "تورنج", "تورينج"])],
    "kia_sportage": [(2, "GT-Line", ["gt-line", "gt line", "gtline", "جي تي لاين"]),
                     (1, "LX", ["lx"]),
                     (0, "GL", ["gl"])],
    "toyota_rav4": [(2, "Limited/Adventure", ["limited", "adventure", "ادفنتشر", "ادفنشر", "ليمتد"]),
                    (1, "XLE", ["xle"]),
                    (0, "LE", ["le"])],
    "hyundai_tucson": [(0, "Comfort", ["comfort", "كمفورت"])],
}
_GENERIC = [(1, "half-full", ["نص فل", "نصف فل", "نص فول", "half full", "half option", "semi full"]),
            (2, "full", ["فل كامل", "فل اوبشن", "فول اوبشن", "فل فل", "full option", "fully loaded"]),
            (0, "standard", ["ستاندر", "استاندر", "ستاندرد", "standard", "بيسك", "basic"])]
_FULL_WORD = re.compile(r"(?<!نص )(?<!نصف )(?<![ا-ي])فل(?![ا-ي])")
_SPEC_RX = {m: [(t, lab, _rx(kw)) for t, lab, kw in v] for m, v in _SPECIFIC.items()}
_GEN_RX = [(t, lab, _rx(kw)) for t, lab, kw in _GENERIC]


def detect(model_key: str, text: str) -> tuple[int | None, str]:
    t = norm(text)
    for tier, label, rx in _SPEC_RX.get(model_key, []):
        if rx.search(t):
            return tier, label
    for tier, label, rx in _GEN_RX[:1]:                    # half-full first: "نص فل" contains "فل"
        if rx.search(t):
            return tier, label
    for tier, label, rx in _GEN_RX[1:2]:
        if rx.search(t) or _FULL_WORD.search(t):
            return tier, label
    if _GEN_RX[2][2].search(t):
        return _GEN_RX[2][0], _GEN_RX[2][1]
    return None, ""


def listing_text(title: str | None, payload: str | dict | None) -> str:
    """Title plus the opening of the ad text (dealer boilerplate further down mentions other cars)."""
    try:
        d = json.loads(payload) if isinstance(payload, str) else (payload or {})
    except ValueError:
        d = {}
    variant = (d.get("status") or {}).get("variant") or ""          # CarSwitch page description: make, model, trim, engine
    return f"{title or ''} {variant} {(d.get('description') or '')[:600]}"
