"""Deal scoring: compare each asking price with peers of the same model.

Expected price = median asking price for (model, year) across all sources seen in
the last 60 days (incl. out-of-band prices, so the benchmark isn't truncated),
adjusted by mileage vs the peer median at ~SAR 0.10 per km (configurable).
Trim matters: a listing is compared with peers of the SAME trim tier when there are
MIN_TRIM_PEERS of them (basis "model+year+trim"); otherwise the (model, year) median is
scaled by that trim's usual premium over the cell (learned from the data, clamped).
Falls back to model-wide median with a per-year step when a (model, year) cell
has < MIN_PEERS listings. Asking prices are not sale prices: read the score as
"cheap vs today's market", not "below true value".
"""
from __future__ import annotations

import statistics
from collections import defaultdict

MIN_PEERS = 4
MIN_TRIM_PEERS = 3      # same-trim peers needed to compare like with like directly
FACTOR_RANGE = (0.85, 1.20)
SAR_PER_KM = 0.10       # rough mileage adjustment
YEAR_STEP = 0.08        # ~8% value per model-year when falling back


def build_benchmarks(rows) -> dict:
    by_cell: dict[tuple, list] = defaultdict(list)
    by_model: dict[str, list] = defaultdict(list)
    for r in rows:
        by_cell[(r["model_key"], r["year"])].append((r["price"], r["mileage_km"], r.get("tier") if hasattr(r, "get") else None))
        by_model[r["model_key"]].append((r["price"], r["year"]))
    return {"cell": by_cell, "model": by_model, "factor": _trim_factors(by_cell)}


def _trim_factors(by_cell) -> dict:
    """Typical price of each trim tier relative to its (model, year) cell, mileage-adjusted: {model: {tier: factor}}."""
    ratios: dict[tuple, list] = defaultdict(list)
    for (model, _year), cell in by_cell.items():
        if len(cell) < MIN_PEERS:
            continue
        kms = [k for _, k, _ in cell if k]
        ref = statistics.median(kms) if kms else None
        adj = [(p + ((k - ref) * SAR_PER_KM if (k and ref) else 0), t) for p, k, t in cell]
        allmed = statistics.median(a for a, _ in adj)
        for tier in {t for _, t in adj if t is not None}:
            ts = [a for a, t in adj if t == tier]
            if len(ts) >= 2:
                ratios[(model, tier)].append(statistics.median(ts) / allmed)
    out: dict[str, dict] = defaultdict(dict)
    for (model, tier), rs in ratios.items():
        if len(rs) >= 2:
            out[model][tier] = min(max(statistics.median(rs), FACTOR_RANGE[0]), FACTOR_RANGE[1])
    return out


def expected_price(b: dict, model: str, year: int, mileage: int | None,
                   tier: int | None = None) -> tuple[float | None, int, str]:
    cell = b["cell"].get((model, year), [])
    if tier is not None:
        same = [c for c in cell if c[2] == tier]
        if len(same) >= MIN_TRIM_PEERS:
            base = statistics.median(p for p, _, _ in same)
            kms = [k for _, k, _ in same if k]
            if mileage and kms:
                base -= (mileage - statistics.median(kms)) * SAR_PER_KM
            return base, len(same), "model+year+trim"
    factor = b.get("factor", {}).get(model, {}).get(tier, 1.0) if tier is not None else 1.0
    if len(cell) >= MIN_PEERS:
        base = statistics.median(p for p, _, _ in cell)
        kms = [k for _, k, _ in cell if k]
        n, how = len(cell), "model+year"
        if mileage and kms:
            base -= (mileage - statistics.median(kms)) * SAR_PER_KM
        return base * factor, n, how + (", trim-adj" if factor != 1.0 else "")
    peers = b["model"].get(model, [])
    if len(peers) >= MIN_PEERS:
        # normalise every peer to the target year with a flat yearly step
        adj = [p * (1 + YEAR_STEP) ** (year - y) for p, y in peers if y]
        if adj:
            return statistics.median(adj) * factor, len(adj), "model-wide (year-adjusted)"
    return None, len(cell), "insufficient peers"


def score(listing_row, b: dict) -> dict:
    exp, n, how = expected_price(b, listing_row["model_key"], listing_row["year"] or 0,
                                 listing_row["mileage_km"], listing_row.get("tier"))
    if not exp or not listing_row["price"]:
        return {"expected": None, "deal_pct": None, "peers": n, "basis": how}
    return {"expected": round(exp), "deal_pct": round((exp - listing_row["price"]) / exp * 100, 1),
            "peers": n, "basis": how}
