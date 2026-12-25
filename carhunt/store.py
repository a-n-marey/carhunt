"""SQLite store: dedupe across runs, first/last seen, possibly-sold detection."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
from pathlib import Path

from . import trim
from .common import Listing, ROOT, now_utc
from .trim import listing_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
  source TEXT, source_id TEXT, url TEXT, title TEXT, model_key TEXT,
  price INTEGER, first_price INTEGER, year INTEGER, mileage_km INTEGER,
  city TEXT, specs TEXT, posted_at TEXT, first_seen TEXT, last_seen TEXT,
  reject_reason TEXT, payload TEXT,
  PRIMARY KEY (source, source_id)
);
CREATE TABLE IF NOT EXISTS runs (run_at TEXT, source TEXT, fetched INTEGER);
CREATE TABLE IF NOT EXISTS changes (
  source TEXT, source_id TEXT, seen_at TEXT, kind TEXT, old TEXT, new TEXT
);
"""
# columns added after the first release; ALTERed in for existing databases
MIGRATIONS = {"updated_at": "TEXT", "comment_count": "INTEGER", "body_hash": "TEXT", "ever_passed": "INTEGER"}


def listing_state(payload: dict) -> str:
    """available | reserved | unavailable, from a stored Listing payload (CarSwitch badges, Syarah booked flag)."""
    st = payload.get("status") or {}
    if st.get("unavailable"):
        return "unavailable"
    if st.get("reserved") or "booked" in (payload.get("flags") or []):
        return "reserved"
    return "available"


class Store:
    def __init__(self, path: str, shared: bool = False):
        p = ROOT / path
        p.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(p, check_same_thread=not shared)   # shared=True: caller serialises access (GUI lock)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(listings)")}
        for col, typ in MIGRATIONS.items():
            if col not in have:
                self.db.execute(f"ALTER TABLE listings ADD COLUMN {col} {typ}")
        # rows that pass the filters now are the ones earlier reports used; idempotent, and committed
        # (an uncommitted UPDATE was lost when only `report` ran)
        self.db.execute("UPDATE listings SET ever_passed = 1 WHERE ever_passed IS NULL AND reject_reason IS NULL")
        self.db.commit()

    def first_seen(self, l: Listing) -> str | None:
        r = self.db.execute("SELECT first_seen FROM listings WHERE source=? AND source_id=?",
                            (l.source, l.source_id)).fetchone()
        return r["first_seen"] if r else None

    def _record_changes(self, l: Listing, body_hash: str, run_at: str) -> None:
        """Compare with the stored row: price moves, edited text, and bumps (updated_at moved)."""
        old = self.db.execute("SELECT price, updated_at, body_hash, payload FROM listings WHERE source=? AND source_id=?",
                              (l.source, l.source_id)).fetchone()
        if not old:
            return
        edited = old["body_hash"] is not None and old["body_hash"] != body_hash
        diffs = []
        if old["price"] != l.price:
            diffs.append(("price", old["price"], l.price))
        if edited:
            diffs.append(("edited", None, None))
        if l.updated_at and old["updated_at"] and old["updated_at"] != l.updated_at and not edited \
                and old["price"] == l.price:
            diffs.append(("bumped", old["updated_at"], l.updated_at))
        try:
            was = listing_state(json.loads(old["payload"] or "{}"))
        except ValueError:
            was = "available"
        now = listing_state(l.to_dict())
        if was != now:
            diffs.append(("state", was, now))
        for kind, a, b in diffs:
            self.db.execute("INSERT INTO changes VALUES (?,?,?,?,?,?)",
                            (l.source, l.source_id, run_at, kind, None if a is None else str(a),
                             None if b is None else str(b)))

    def changes_for(self, source: str, source_id: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT seen_at, kind, old, new FROM changes WHERE source=? AND source_id=? "
                               "ORDER BY seen_at", (source, source_id)).fetchall()

    def upsert(self, l: Listing, reject_reason: str | None, run_at: str) -> None:
        body_hash = hashlib.sha1(f"{l.title}\n{l.description}".encode()).hexdigest()[:16] if l.description else None
        self._record_changes(l, body_hash, run_at)
        self.db.execute("""
        INSERT INTO listings (source, source_id, url, title, model_key, price, first_price, year,
            mileage_km, city, specs, posted_at, first_seen, last_seen, reject_reason, payload,
            updated_at, comment_count, body_hash, ever_passed)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(source, source_id) DO UPDATE SET
            url=excluded.url, title=excluded.title, model_key=excluded.model_key,
            price=excluded.price, year=excluded.year, mileage_km=excluded.mileage_km,
            city=excluded.city, specs=excluded.specs,
            posted_at=COALESCE(listings.posted_at, excluded.posted_at),
            last_seen=excluded.last_seen, reject_reason=excluded.reject_reason,
            payload=excluded.payload, updated_at=excluded.updated_at,
            ever_passed=MAX(COALESCE(listings.ever_passed, 0), COALESCE(excluded.ever_passed, 0)),
            comment_count=excluded.comment_count, body_hash=COALESCE(excluded.body_hash, listings.body_hash)
        """, (l.source, l.source_id, l.url, l.title, l.model_key, l.price, l.price, l.year,
              l.mileage_km, l.city, l.specs, l.posted_at, run_at, run_at, reject_reason,
              json.dumps(l.to_dict(), ensure_ascii=False), l.updated_at, l.comment_count, body_hash, 1 if reject_reason is None else 0))

    def log_run(self, source: str, fetched: int, run_at: str) -> None:
        self.db.execute("INSERT INTO runs VALUES (?,?,?)", (run_at, source, fetched))

    def commit(self) -> None:
        self.db.commit()

    def active(self, run_at: str) -> list[sqlite3.Row]:
        """Passing listings seen in each source's latest run (sources can be fetched separately)."""
        return self.db.execute(
            "SELECT * FROM listings WHERE reject_reason IS NULL AND last_seen = "
            "(SELECT MAX(run_at) FROM runs WHERE runs.source = listings.source)").fetchall()

    def latest_run(self, source: str) -> str | None:
        r = self.db.execute("SELECT MAX(run_at) m FROM runs WHERE source=?", (source,)).fetchone()
        return r["m"] if r else None

    def ever_kept(self) -> list[sqlite3.Row]:
        """Every listing that passed the code filters in some run (the report keeps them after they vanish)."""
        return self.db.execute("SELECT * FROM listings WHERE ever_passed = 1").fetchall()

    def disappeared(self, sources: list[str]) -> list[sqlite3.Row]:
        """Previously-passing listings that were not seen in their source's latest run."""
        q = ",".join("?" * len(sources))
        return self.db.execute(
            "SELECT * FROM listings WHERE reject_reason IS NULL AND source IN (%s) AND last_seen < "
            "(SELECT MAX(run_at) FROM runs WHERE runs.source = listings.source)" % q, tuple(sources)).fetchall()

    def market_rows(self) -> list[dict]:
        """Everything with model/year/price seen in the last 60 days (for benchmarks), with its trim tier."""
        since = (now_utc() - dt.timedelta(days=60)).isoformat()
        out = []
        for r in self.db.execute(
                "SELECT model_key, year, mileage_km, price, title, payload FROM listings "
                "WHERE model_key IS NOT NULL AND year IS NOT NULL AND price BETWEEN 10000 AND 400000 "
                "AND last_seen >= ?", (since,)).fetchall():
            tier, _ = trim.detect(r["model_key"], listing_text(r["title"], r["payload"]))
            out.append({"model_key": r["model_key"], "year": r["year"], "mileage_km": r["mileage_km"],
                        "price": r["price"], "tier": tier})
        return out
