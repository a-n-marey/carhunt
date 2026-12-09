"""Keyword hints for the Claude review step (Haraj/Syarah only).

These never exclude on their own — they are attached as `hints` so the reviewer
reads the listing with them in mind. Claude makes the keep/exclude call.
"""
import re

from .common import ARABIC_DIGITS

HINTS = {
    "accident":       r"مصدوم|صدمة|صدمه|حادث|مضروب|ضربة|ضربه|accident|damaged",
    "chassis":        r"شاصي|شاص(?:ي)? (?:ضارب|مضروب|معدل|مسحوب)|chassis",
    "flood_fire":     r"غرق|غريق|محترق|حريق|flood",
    "parts_scrap":    r"تشليح|قطع غيار|للقطع|سكراب|scrap|parts only",
    "import_spec":    r"وارد\s*(?:امريكا|أمريكا|كندا|كوري|كوريا|الصين|اليابان)|امريكي|أمريكي|كندي|كوري\b|american spec|canadian",
    "taxi_fleet":     r"تاكسي|اجرة|أجرة|ليموزين|كريم|اوبر|أوبر|تأجير|taxi|uber|careem",
    "swap_only":      r"للبدل فقط|بدل فقط|البدل فقط",
    "finance_transfer": r"تنازل|للتنازل|اقساط متبقية|أقساط متبقية|عليها اقساط|عليها أقساط",
    "major_mech":     r"قير (?:خربان|تالف|يبي)|مكينة (?:خربانة|تالفة|يبيلها)|يحتاج مكينة|موتور (?:خربان|تالف)|ضرب(?:ت)? المكينة",
    "repaint":        r"رش كامل|مرشوش|رش خفيف|بويه|بوية|repaint",
    "placeholder_price": r"^(?:1|11|111|1111|555555|1111111)$",
}
_RX = {k: re.compile(v, re.I) for k, v in HINTS.items()}


def hints(title: str, description: str, price) -> list[str]:
    text = f"{title} {description}"
    out = [k for k, rx in _RX.items() if k != "placeholder_price" and rx.search(text)]
    if price is not None and _RX["placeholder_price"].match(str(price)):
        out.append("placeholder_price")
    return out


_PRICE_RX = re.compile(r"(?<![\d,.])(\d{1,3}(?:,\d{3})+|\d{4,6}|\d{2,3}\s*(?:الف|ألف|k))(?![\d])", re.I)


def _to_sar(tok: str) -> int:
    tok = tok.translate(ARABIC_DIGITS).lower()
    n = int(re.sub(r"\D", "", tok))
    return n * 1000 if re.search(r"[الأاk]", tok) and n < 1000 else n


def comment_prices(comments: list[dict]) -> list[int]:
    """Price-looking numbers the seller wrote in comments, oldest first (asking price is often given there)."""
    toks = [m.group(1) for c in comments if c.get("by_seller") for m in _PRICE_RX.finditer(c["body"])]
    return [v for v in map(_to_sar, toks) if not (1990 <= v <= 2035)]     # a bare year is not a price
