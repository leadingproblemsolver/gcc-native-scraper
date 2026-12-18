#!/usr/bin/env python3
"""
enrich_amenities.py - fill the empty amenity / price fields in the canonical restaurant JSON.

Sources (Google is required; Outscraper is optional and disabled by default):
  1. Google Places API (New) - Place Details by place ID  (authoritative, wins on conflict)
  2. Outscraper google-maps-search by place ID            (Maps "About" tab; fills what Google lacks)

Rules
  * Never guesses. A field absent from both sources stays null (never false-by-absence).
  * Never overwrites a value already present in the input row.
  * Output keeps the canonical keys exactly. Raw About data, per-field provenance and
    Google-vs-Outscraper conflicts go to a sidecar file (amenities_extra.json).
  * Resumable: every API result is appended to a JSONL cache before anything else happens.

Usage
  export GOOGLE_PLACES_API_KEY=...
  python enrich_amenities.py --input qatar-restaurants-1000.json --pilot 25   # spread sample; Outscraper off
  python enrich_amenities.py --input qatar-restaurants-1000.json --use-outscraper  # opt into Outscraper

Outputs (next to --input unless --out is given)
  <input>.enriched.json            canonical rows with the new fields filled
  <workdir>/amenities_extra.json   raw About + provenance + conflicts
  <workdir>/report.json            fill rate per field, before vs after
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import quote

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

# --------------------------------------------------------------------------- fields

BOOL_FIELDS = [
    "outdoor_seating", "takeout", "delivery", "dine_in", "curbside_pickup", "allows_dogs",
    "good_for_children", "good_for_groups", "good_for_watching_sports", "menu_for_children",
    "restroom", "serves_beer", "serves_cocktails", "serves_coffee", "serves_dessert",
    "serves_vegetarian", "serves_wine",
]
STR_FIELDS = ["parking", "payment", "accessibility", "price_level", "price_band", "price_range"]
TARGET_FIELDS = BOOL_FIELDS + STR_FIELDS

# --------------------------------------------------------------------------- Google

G_BASE = "https://places.googleapis.com/v1/places/"
G_MASK_CORE = [
    "id", "priceLevel", "priceRange",
    "outdoorSeating", "takeout", "delivery", "dineIn", "curbsidePickup", "allowsDogs",
    "goodForChildren", "goodForGroups", "goodForWatchingSports", "menuForChildren", "restroom",
    "servesBeer", "servesCocktails", "servesCoffee", "servesDessert", "servesVegetarianFood",
    "servesWine", "paymentOptions", "parkingOptions", "accessibilityOptions",
]
# Optional, kept out of the default mask so a field-name change can never 400 the whole run.
G_MASK_EXTRAS = ["liveMusic", "reservable", "servesBreakfast", "servesBrunch", "servesLunch", "servesDinner"]

PRICE_BANDS = {
    "PRICE_LEVEL_FREE": "Free",
    "PRICE_LEVEL_INEXPENSIVE": "$",
    "PRICE_LEVEL_MODERATE": "$$",
    "PRICE_LEVEL_EXPENSIVE": "$$$",
    "PRICE_LEVEL_VERY_EXPENSIVE": "$$$$",
}
G_BOOL_KEYS = {
    "outdoor_seating": "outdoorSeating", "takeout": "takeout", "delivery": "delivery",
    "dine_in": "dineIn", "curbside_pickup": "curbsidePickup", "allows_dogs": "allowsDogs",
    "good_for_children": "goodForChildren", "good_for_groups": "goodForGroups",
    "good_for_watching_sports": "goodForWatchingSports", "menu_for_children": "menuForChildren",
    "restroom": "restroom", "serves_beer": "servesBeer", "serves_cocktails": "servesCocktails",
    "serves_coffee": "servesCoffee", "serves_dessert": "servesDessert",
    "serves_vegetarian": "servesVegetarianFood", "serves_wine": "servesWine",
}


def _humanize(key: str) -> str:
    return re.sub(r"([A-Z])", r" \1", key).lower().strip()


def _true_keys(obj) -> str | None:
    if not isinstance(obj, dict):
        return None
    keys = [_humanize(k) for k, v in obj.items() if v is True]
    return "; ".join(keys) if keys else None


def _money(m) -> str | None:
    if not isinstance(m, dict):
        return None
    return f"{m.get('currencyCode', '')} {m.get('units', 0)}".strip()


def _price_range(r) -> str | None:
    if not isinstance(r, dict) or not r.get("startPrice"):
        return None
    start = _money(r["startPrice"])
    end = r.get("endPrice")
    return f"{start}\u2013{end.get('units', '')}" if end else f"{start}+"


def google_to_fields(raw: dict) -> dict:
    """Same mapping as zip A's normalizePlace, so strings match the format you already know."""
    out: dict = {}
    for field, key in G_BOOL_KEYS.items():
        v = raw.get(key)
        out[field] = v if isinstance(v, bool) else None
    out["parking"] = _true_keys(raw.get("parkingOptions"))
    out["payment"] = _true_keys(raw.get("paymentOptions"))
    out["accessibility"] = _true_keys(raw.get("accessibilityOptions"))
    pl = raw.get("priceLevel")
    out["price_level"] = pl or None
    out["price_band"] = PRICE_BANDS.get(pl) if pl else None
    out["price_range"] = _price_range(raw.get("priceRange"))
    return out


# --------------------------------------------------------------------------- accessibility (tri-state)
# `accessibility` (string) lists only TRUE items, so it cannot say "not accessible". These sub-fields can:
# True/False only when the source stated it, None when the source is silent.
ACC_GOOGLE = {
    "acc_parking": "wheelchairAccessibleParking", "acc_entrance": "wheelchairAccessibleEntrance",
    "acc_restroom": "wheelchairAccessibleRestroom", "acc_seating": "wheelchairAccessibleSeating",
}
ACC_ABOUT = {"acc_parking": ("parking",), "acc_entrance": ("entrance",),
             "acc_restroom": ("restroom", "toilet"), "acc_seating": ("seating",)}


def google_acc(raw: dict) -> dict:
    opts = raw.get("accessibilityOptions")
    opts = opts if isinstance(opts, dict) else {}
    return {f: (opts[k] if isinstance(opts.get(k), bool) else None) for f, k in ACC_GOOGLE.items()}


def about_acc(about: dict | None) -> dict:
    _, by_group = _flat_about(about or {})
    entries = by_group.get("accessibility", {})
    out = {}
    for f, words in ACC_ABOUT.items():
        out[f] = next((v for k, v in entries.items() if any(w in k for w in words)), None)
    return out


def merge_acc(g: dict | None, o: dict | None) -> tuple[dict, dict]:
    """Google wins; Outscraper only fills what Google is silent on. -> (values, sources)."""
    vals, src = {}, {}
    for f in ACC_GOOGLE:
        gv, ov = (g or {}).get(f), (o or {}).get(f)
        vals[f] = gv if gv is not None else ov
        src[f] = "google" if gv is not None else ("outscraper" if ov is not None else None)
    return vals, src


class _Throttle:
    """Small thread-safe token bucket for Google Places request starts."""

    def __init__(self, qps: float):
        self.rate = qps
        self.capacity = max(1.0, qps)
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self.lock = threading.Lock()
        self.total_waited = 0.0

    def acquire(self) -> float:
        waited = 0.0
        while True:
            with self.lock:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    self.total_waited += waited
                    return waited
                delay = (1.0 - self.tokens) / self.rate
            time.sleep(delay)
            waited += delay


class _GoogleMask:
    """Shared, append-only record of fields dropped after invalid-mask responses."""

    def __init__(self, fields: list[str], max_drops: int, log_path: Path):
        self.fields = list(fields)
        self.max_drops = max_drops
        self.log_path = log_path
        self.dropped: set[str] = set()
        self.lock = threading.Lock()

    def current(self) -> str:
        with self.lock:
            return ",".join(self.fields)

    def known_fields(self) -> set[str]:
        with self.lock:
            return set(self.fields) | self.dropped

    def drop(self, field: str, error: str) -> bool:
        with self.lock:
            if field in self.dropped:
                return True
            if field not in self.fields:
                return False
            if len(self.dropped) >= self.max_drops:
                raise RuntimeError(
                    f"Google field-mask drops exceeded --max-mask-drops={self.max_drops}; "
                    f"cannot drop {field!r}"
                )
            self.fields.remove(field)
            self.dropped.add(field)
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"field": field, "error": error[:500]}, ensure_ascii=False) + "\n")
            return True


def _parse_invalid_field(message: str, known_fields: set[str]) -> str | None:
    if not re.search(r"unknown|invalid|cannot find|not found|unrecognized|unsupported", message, re.I):
        return None
    patterns = (
        r"(?:unknown|invalid|unrecognized|unsupported)\s+(?:field(?:\s+name)?|name)\s*[:=]?\s*[`'\"]?([A-Za-z][A-Za-z0-9_.]*)",
        r"(?:cannot find|could not find|not found)\s+(?:the\s+)?(?:field|name)\s*[:=]?\s*[`'\"]?([A-Za-z][A-Za-z0-9_.]*)",
        r"(?:field|name)\s+[`'\"]([A-Za-z][A-Za-z0-9_.]*)[`'\"]\s+(?:is\s+)?(?:unknown|invalid|not found|unsupported)",
        r"(?:field|name)\s*[:=]\s*[`'\"]?([A-Za-z][A-Za-z0-9_.]*)",
        r"[`'\"]([A-Za-z][A-Za-z0-9_.]*)[`'\"]",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, message, re.I):
            candidate = match.group(1).split(".")[-1].strip(".,:;)")
            if candidate in known_fields:
                return candidate
    return None


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        from email.utils import parsedate_to_datetime
        from datetime import datetime, timezone

        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def google_fetch(
    session,
    api_key: str,
    place_id: str,
    mask: str,
    retries: int = 5,
    language: str = "en",
    region: str = "",
    throttle: _Throttle | None = None,
    mask_state: _GoogleMask | None = None,
    on_result=None,
) -> dict:
    url = G_BASE + quote(place_id, safe="")
    params = {"languageCode": language}
    if region:
        params["regionCode"] = region
    soft_retries = 0
    mask_retry_used = False
    last = "no attempt"

    def record(result: dict) -> dict:
        if on_result is not None:
            on_result(result)
        return result

    while True:
        if throttle is not None:
            throttle.acquire()
        request_mask = mask_state.current() if mask_state is not None else mask
        try:
            r = session.get(
                url,
                headers={"X-Goog-Api-Key": api_key, "X-Goog-FieldMask": request_mask},
                params=params,
                timeout=30,
            )
        except Exception as e:  # network hiccup
            last = f"exception {e}"
            record({"id": place_id, "error": last})
            if soft_retries >= retries:
                return {"id": place_id, "error": last}
            time.sleep(2 ** soft_retries + random.random())
            soft_retries += 1
            continue

        if r.status_code == 200:
            return record({"id": place_id, "raw": r.json()})

        last = f"{r.status_code} {r.text[:200]}"
        record({"id": place_id, "error": last})
        if r.status_code == 400 and not mask_retry_used and mask_state is not None:
            bad_field = _parse_invalid_field(r.text, mask_state.known_fields())
            if bad_field and mask_state.drop(bad_field, r.text):
                mask_retry_used = True
                continue

        if r.status_code == 429 or 500 <= r.status_code <= 599:
            if soft_retries >= retries:
                return {"id": place_id, "error": last}
            retry_after = _retry_after_seconds(r.headers.get("Retry-After"))
            delay = 2 ** soft_retries + random.random()
            if retry_after is not None:
                delay = max(delay, retry_after)
            time.sleep(delay)
            soft_retries += 1
            continue
        return {"id": place_id, "error": last}


# --------------------------------------------------------------------------- Outscraper

O_BASE = os.environ.get("OUTSCRAPER_BASE", "https://api.outscraper.cloud")
O_FIELDS = "query,name,place_id,about,range,business_status"


def _norm(s: str) -> str:
    s = str(s).replace("\u2019", "'").replace("-", " ").lower()
    return re.sub(r"\s+", " ", s).strip()


# canonical bool field -> About entry names (normalised). Looked up in any group.
ABOUT_BOOL = {
    "dine_in": ["dine in"],
    "takeout": ["takeout", "takeaway"],
    "delivery": ["delivery"],
    "curbside_pickup": ["curbside pickup"],
    "outdoor_seating": ["outdoor seating"],
    "allows_dogs": ["dogs allowed"],
    "good_for_children": ["good for kids", "good for children"],
    "good_for_groups": ["groups"],
    "good_for_watching_sports": ["good for watching sports"],
    "menu_for_children": ["kids' menu", "kids menu", "children's menu"],
    "restroom": ["restroom", "toilet"],
    "serves_beer": ["beer"],
    "serves_cocktails": ["cocktails"],
    "serves_coffee": ["coffee"],
    "serves_dessert": ["dessert"],
    "serves_vegetarian": ["vegetarian options"],
    "serves_wine": ["wine"],
}
# About "Payments" entry -> Google-style wording
ABOUT_PAYMENT = {
    "credit cards": "accepts credit cards",
    "debit cards": "accepts debit cards",
    "nfc mobile payments": "accepts nfc",
    "nfc": "accepts nfc",
    "cash only": "accepts cash only",
}


def _flat_about(about: dict) -> tuple[dict, dict]:
    """-> (entry_name -> bool, group_name -> {entry_name: bool}) with normalised names."""
    by_entry: dict = {}
    by_group: dict = {}
    for group, entries in (about or {}).items():
        if not isinstance(entries, dict):
            continue
        g = _norm(group)
        by_group.setdefault(g, {})
        for k, v in entries.items():
            if isinstance(v, bool):
                nk = _norm(k)
                by_group[g][nk] = v
                by_entry.setdefault(nk, v)
    return by_entry, by_group


def about_to_fields(about: dict | None, rng: str | None) -> tuple[dict, list]:
    """Map the Maps About tab (+ price 'range') to canonical fields. -> (fields, unmapped_entries)."""
    out = {f: None for f in TARGET_FIELDS}
    unmapped: list = []
    by_entry, by_group = _flat_about(about or {})

    for field, names in ABOUT_BOOL.items():
        for n in names:
            if n in by_entry:
                out[field] = by_entry[n]
                break

    # parking: group "Parking", only true entries, wording already close to Google's
    parking = [k.replace(" car park", " parking lot") for k, v in by_group.get("parking", {}).items() if v]
    out["parking"] = "; ".join(parking) or None

    # payment: map known wording, report the rest
    pay = []
    for k, v in by_group.get("payments", {}).items():
        if not v:
            continue
        if k in ABOUT_PAYMENT:
            pay.append(ABOUT_PAYMENT[k])
        else:
            unmapped.append(f"Payments/{k}")
    out["payment"] = "; ".join(pay) or None

    # accessibility: true entries, normalise to Google's "wheelchair accessible <x>" wording
    acc = []
    for k, v in by_group.get("accessibility", {}).items():
        if not v:
            continue
        k2 = k.replace(" parking lot", " parking").replace(" car park", " parking").replace(" toilet", " restroom")
        acc.append(k2)
    out["accessibility"] = "; ".join(acc) or None

    # price: "$$$" is a band; anything else non-empty is treated as a range string
    if isinstance(rng, str) and rng.strip():
        if re.fullmatch(r"\${1,4}", rng.strip()):
            out["price_band"] = rng.strip()
        else:
            out["price_range"] = rng.strip()
    return out, unmapped


def _o_headers(api_key: str) -> dict:
    return {"X-API-KEY": api_key}


def outscraper_batch(session, api_key: str, ids: list[str], poll_s: float = 10, timeout_s: float = 1800) -> dict:
    """One async request for many place IDs. -> {place_id: item_or_None}. Raises on hard failure."""
    r = session.post(
        O_BASE + "/google-maps-search",
        json={"query": ids, "limit": 1, "async": True, "language": "en", "region": "QA", "fields": O_FIELDS},
        headers=_o_headers(api_key),
        timeout=120,
    )
    if r.status_code in (401, 402, 422):
        raise RuntimeError(f"Outscraper {r.status_code}: {r.text[:300]}")
    r.raise_for_status()
    body = r.json()
    deadline = time.time() + timeout_s
    while not (isinstance(body, dict) and body.get("status") == "Success" and "data" in body):
        status = body.get("status") if isinstance(body, dict) else None
        if status in ("Failure", "Error"):
            raise RuntimeError(f"Outscraper request failed: {body}")
        loc = body.get("results_location") if isinstance(body, dict) else None
        if not loc:
            raise RuntimeError(f"Outscraper: unexpected response {str(body)[:300]}")
        if time.time() > deadline:
            raise TimeoutError(f"Outscraper request still pending after {timeout_s}s: {loc}")
        time.sleep(poll_s)
        pr = session.get(loc, headers=_o_headers(api_key), timeout=60)
        pr.raise_for_status()
        body = pr.json()

    data = body["data"]
    result: dict = {pid: None for pid in ids}
    flat = [(i, item) for i, group in enumerate(data) for item in (group if isinstance(group, list) else [group])]
    for i, item in flat:
        if not isinstance(item, dict):
            continue
        key = item.get("query") if item.get("query") in result else None
        if key is None and i < len(ids) and len(data) == len(ids):
            key = ids[i]  # positional fallback
        if key is None and item.get("place_id") in result:
            key = item["place_id"]
        if key is not None and result[key] is None:
            result[key] = item
    return result


# --------------------------------------------------------------------------- cache

class Cache:
    """Append-only JSONL; last line per id wins; hard errors are retried on the next run except 404s."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.data: dict = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        rec = json.loads(line)
                        self.data[rec["id"]] = rec
                    except Exception:
                        continue

    def done(self, pid: str) -> bool:
        rec = self.data.get(pid)
        if rec is None:
            return False
        err = rec.get("error")
        return err is None or str(err).startswith("404")

    def put(self, rec: dict) -> None:
        with self.lock:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self.data[rec["id"]] = rec


# --------------------------------------------------------------------------- merge

def _same(a, b) -> bool:
    if isinstance(a, str) and isinstance(b, str) and ";" in (a + b):
        return {x.strip() for x in a.split(";")} == {x.strip() for x in b.split(";")}
    return a == b


def merge_row(row: dict, g: dict | None, o: dict | None) -> tuple[dict, dict]:
    """-> (new_row, meta). Existing non-empty values in the row are never overwritten."""
    new = dict(row)
    sources, conflicts = {}, {}
    for f in TARGET_FIELDS:
        existing = row.get(f)
        if existing not in (None, "", []):
            continue
        gv = (g or {}).get(f)
        ov = (o or {}).get(f)
        if gv is not None:
            new[f] = gv
            sources[f] = "google"
            if ov is not None and not _same(gv, ov):
                conflicts[f] = {"google": gv, "outscraper": ov}
        elif ov is not None:
            new[f] = ov
            sources[f] = "outscraper"
    return new, {"sources": sources, "conflicts": conflicts}


def filled_count(row: dict) -> int:
    return sum(1 for f in TARGET_FIELDS if row.get(f) not in (None, "", []))


def is_sparse(row: dict, max_filled: int) -> bool:
    """Sparse = at most `max_filled` of the target fields already populated."""
    return filled_count(row) <= max_filled


def fill_counts(rows: list[dict]) -> dict:
    return {f: sum(1 for r in rows if r.get(f) not in (None, "", [])) for f in TARGET_FIELDS}


# --------------------------------------------------------------------------- main

def main(argv=None, session_factory=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True, help="canonical rows JSON (list of objects with an 'id')")
    ap.add_argument("--out", help="enriched JSON path (default: <input>.enriched.json)")
    ap.add_argument("--workdir", default="enrich_work", help="cache, sidecar and report directory")
    ap.add_argument("--pilot", type=int, default=0, help="only process N rows, spread evenly over the file")
    ap.add_argument("--threads", type=int, default=8, help="parallel Google requests")
    ap.add_argument("--batch", type=int, default=250, help="place IDs per Outscraper request (max 1000)")
    ap.add_argument("--skip-google", action="store_true")
    outscraper_group = ap.add_mutually_exclusive_group()
    outscraper_group.add_argument(
        "--skip-outscraper", dest="skip_outscraper", action="store_true", default=True,
        help="disable optional Outscraper enrichment (default)",
    )
    outscraper_group.add_argument(
        "--use-outscraper", dest="skip_outscraper", action="store_false",
        help="enable optional Outscraper enrichment",
    )
    ap.add_argument("--only-sparse", action="store_true",
                    help="restrict the whole run (Google + Outscraper) to sparse rows")
    ap.add_argument("--sparse-max-filled", type=int, default=2,
                    help="a row is sparse when <= N target fields are populated (default: 2)")
    ap.add_argument("--google-all", action="store_true",
                    help="also re-fetch Google for rows that already have data (default: skip them)")
    ap.add_argument("--extras", action="store_true", help="also request liveMusic/reservable/serves* meal fields (raw cache only)")
    ap.add_argument("--google-language", default="en", help="Google Places languageCode (default: en)")
    ap.add_argument("--google-region", default="", help="Google Places regionCode (omitted when empty)")
    ap.add_argument("--google-qps", type=float, default=10, help="Google request rate limit (default: 10 QPS)")
    ap.add_argument("--retries", type=int, default=5, help="Google soft-error retries (default: 5)")
    ap.add_argument("--max-mask-drops", type=int, default=3, help="maximum invalid Google mask fields dropped per run")
    ap.add_argument("--price-per-1k", type=float, default=25, help="Google cost estimate per 1,000 requests (default: 25)")
    ap.add_argument(
        "--google-price-tier", action="store_true",
        help="mark the non-blocking Google cost estimate as a paid-tier warning",
    )
    args = ap.parse_args(argv)
    if args.google_qps <= 0:
        ap.error("--google-qps must be greater than zero")
    if args.retries < 0:
        ap.error("--retries must be zero or greater")
    if args.max_mask_drops < 0:
        ap.error("--max-mask-drops must be zero or greater")
    if args.sparse_max_filled < 0:
        ap.error("--sparse-max-filled must be zero or greater")

    if session_factory is None:
        if requests is None:
            print("pip install requests", file=sys.stderr)
            return 2
        session_factory = requests.Session

    src = Path(args.input)
    rows = json.loads(src.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not all(isinstance(r, dict) and r.get("id") for r in rows):
        print("Input must be a JSON list of objects that each have an 'id' (Google place ID).", file=sys.stderr)
        return 2

    pool = [r for r in rows if is_sparse(r, args.sparse_max_filled)] if args.only_sparse else rows
    if args.only_sparse:
        print(f"--only-sparse: {len(pool)}/{len(rows)} rows have <= {args.sparse_max_filled} populated target fields")
    if args.pilot and args.pilot < len(pool):
        step = len(pool) / args.pilot
        selected = [pool[int(i * step)] for i in range(args.pilot)]
    else:
        selected = pool
    ids = [r["id"] for r in selected]
    # Google: rows the export already populated rarely gain anything; skip unless --google-all.
    if args.google_all:
        google_ids = ids
    else:
        google_ids = [r["id"] for r in selected if is_sparse(r, args.sparse_max_filled)]
        print(f"Google: skipping {len(ids) - len(google_ids)} populated rows (use --google-all to include)")

    work = Path(args.workdir)
    work.mkdir(parents=True, exist_ok=True)
    g_cache = Cache(work / "google.jsonl")
    o_cache = Cache(work / "outscraper.jsonl")

    # ---- Google phase
    throttle = _Throttle(args.google_qps)
    google_mask = _GoogleMask(
        G_MASK_CORE + (G_MASK_EXTRAS if args.extras else []),
        args.max_mask_drops,
        work / "google_mask_drops.jsonl",
    )
    if not args.skip_google:
        todo = [i for i in google_ids if not g_cache.done(i)]
        estimate = len(todo) * args.price_per_1k / 1000
        label = "WARNING: Google paid-tier estimate" if args.google_price_tier else "Google cost estimate"
        print(f"{label}: {len(todo)} requests, about ${estimate:.2f} at ${args.price_per_1k:g}/1k; estimate only")
        if todo:
            key = os.environ.get("GOOGLE_PLACES_API_KEY")
            if not key:
                print("Set GOOGLE_PLACES_API_KEY (or use --skip-google).", file=sys.stderr)
                return 2
            session = session_factory()
            done = 0
            with ThreadPoolExecutor(max_workers=args.threads) as ex:
                futs = [
                    ex.submit(
                        google_fetch, session, key, pid, ",".join(G_MASK_CORE),
                        retries=args.retries,
                        language=args.google_language,
                        region=args.google_region,
                        throttle=throttle,
                        mask_state=google_mask,
                        on_result=g_cache.put,
                    )
                    for pid in todo
                ]
                for fut in as_completed(futs):
                    fut.result()
                    done += 1
                    if done % 50 == 0 or done == len(todo):
                        print(f"  google {done}/{len(todo)}")
        else:
            print("Google: all requested IDs already cached")

    # ---- Outscraper phase
    outscraper_status = "skipped:disabled by default"
    if not args.skip_outscraper:
        todo = [i for i in ids if not o_cache.done(i)]
        key = os.environ.get("OUTSCRAPER_API_KEY")
        if not key and todo:
            reason = "missing OUTSCRAPER_API_KEY"
            outscraper_status = f"skipped:{reason}"
            print(f"Outscraper disabled for this run: {reason}.", file=sys.stderr)
        else:
            outscraper_status = "enabled"
            if todo:
                size = max(1, min(args.batch, 1000))
                session = session_factory()
                for s in range(0, len(todo), size):
                    chunk = todo[s:s + size]
                    print(f"Outscraper: batch {s // size + 1} ({len(chunk)} IDs, async, polling)")
                    try:
                        res = outscraper_batch(session, key, chunk)
                    except Exception as e:
                        match = re.search(r"\b(401|402|422)\b", str(e))
                        if match:
                            reason = f"Outscraper {match.group(1)}"
                            outscraper_status = f"skipped:{reason}"
                            print(f"Outscraper disabled for this run: {reason}.", file=sys.stderr)
                            break
                        print(f"  batch failed: {e}", file=sys.stderr)
                        for pid in chunk:
                            o_cache.put({"id": pid, "error": f"batch failed: {e}"})
                        continue
                    for pid in chunk:
                        item = res.get(pid)
                        o_cache.put({"id": pid, "item": item} if item else {"id": pid, "item": None, "empty": True})
            else:
                print("Outscraper: all requested IDs already cached")

    # ---- merge (no network)
    id_set = set(ids)
    out_rows = []
    extra: dict = {}
    before = fill_counts(selected)
    for r in rows:
        pid = r["id"]
        if pid not in id_set:
            out_rows.append(r)
            continue
        grec = g_cache.data.get(pid) or {}
        orec = o_cache.data.get(pid) or {}
        g_fields = google_to_fields(grec["raw"]) if "raw" in grec else None
        item = orec.get("item")
        o_fields, unmapped = (about_to_fields(item.get("about"), item.get("range")) if item else (None, []))
        new, meta = merge_row(r, g_fields, o_fields)
        acc_vals, acc_src = merge_acc(
            google_acc(grec["raw"]) if "raw" in grec else None,
            about_acc(item.get("about")) if item else None,
        )
        out_rows.append(new)
        extra[pid] = {
            "about": item.get("about") if item else None,
            "outscraper_range": item.get("range") if item else None,
            "sources": meta["sources"],
            "conflicts": meta["conflicts"],
            "unmapped_about": unmapped,
            "accessibility_detail": acc_vals,
            "accessibility_detail_sources": acc_src,
            "google_error": grec.get("error"),
            "outscraper_error": orec.get("error"),
            "google_extras": {k: v for k, v in (grec.get("raw") or {}).items() if k in G_MASK_EXTRAS},
        }

    after_rows = [o for o in out_rows if o["id"] in id_set]
    after = fill_counts(after_rows)
    n = len(after_rows)
    outscraper_skipped = outscraper_status.startswith("skipped:")
    google_errors = [
        (g_cache.data.get(pid) or {}).get("error")
        for pid in ids
        if (g_cache.data.get(pid) or {}).get("error")
    ]
    google_hard_errors = 0
    google_soft_errors = 0
    for error in google_errors:
        status = re.match(r"(\d{3})\b", str(error))
        code = int(status.group(1)) if status else None
        if str(error).startswith("exception ") or code == 429 or (code is not None and 500 <= code <= 599):
            google_soft_errors += 1
        else:
            google_hard_errors += 1

    report = {
        "rows_processed": n,
        "fill_before": before,
        "fill_after": after,
        "from_google": {f: sum(1 for e in extra.values() if e["sources"].get(f) == "google") for f in TARGET_FIELDS},
        "from_outscraper": {f: sum(1 for e in extra.values() if e["sources"].get(f) == "outscraper") for f in TARGET_FIELDS},
        "conflicts": sum(len(e["conflicts"]) for e in extra.values()),
        "google_errors": sum(1 for e in extra.values() if e["google_error"]),
        "outscraper_errors": 0 if outscraper_skipped else sum(1 for e in extra.values() if e["outscraper_error"]),
        "outscraper_no_match": 0 if outscraper_skipped else sum(1 for pid in ids if (o_cache.data.get(pid) or {}).get("empty")),
        "outscraper_about_present": 0 if outscraper_skipped else sum(1 for e in extra.values() if e["about"]),
        "google_mask_dropped": len(google_mask.dropped),
        "google_throttled_seconds": throttle.total_waited,
        "google_hard_errors": google_hard_errors,
        "google_soft_errors": google_soft_errors,
        "outscraper_status": outscraper_status,
        "google_language": args.google_language,
        "google_region": args.google_region,
    }

    out_path = Path(args.out) if args.out else src.with_suffix(".enriched.json")
    out_path.write_text(json.dumps(out_rows, ensure_ascii=False, indent=2), encoding="utf-8")
    (work / "amenities_extra.json").write_text(json.dumps(extra, ensure_ascii=False, indent=2), encoding="utf-8")
    (work / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\nFill rate over {n} rows (before -> after)  [google/outscraper]")
    for f in TARGET_FIELDS:
        print(f"  {f:26}{before[f]:5} -> {after[f]:5}   [{report['from_google'][f]}/{report['from_outscraper'][f]}]")
    print(f"\nconflicts: {report['conflicts']}  google errors: {report['google_errors']}  "
          f"outscraper errors: {report['outscraper_errors']}  outscraper no match: {report['outscraper_no_match']}  "
          f"rows with About data: {report['outscraper_about_present']}")
    print(f"Outscraper: {outscraper_status}")
    print(f"wrote {out_path}, {work / 'amenities_extra.json'}, {work / 'report.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
