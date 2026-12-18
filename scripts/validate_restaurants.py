#!/usr/bin/env python3
"""Validate canonical restaurant JSON against the shared field contract."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "lib" / "restaurant-fields.json"
CANONICAL_GROUPS = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
CANONICAL_FIELDS = tuple(field for group in CANONICAL_GROUPS.values() for field in group)
FIELD_SET = set(CANONICAL_FIELDS)
BOOLEAN_FIELDS = set(CANONICAL_GROUPS["amenities_boolean"])
STRING_FIELDS = {
    "id", "restaurantName", "name_en", "name_ar", "primary_type", "formatted_address",
    "addr_building", "addr_street", "addr_zone", "addr_area", "google_maps_url", "phone",
    "phone_intl", "website", "price_level", "price_band", "price_range", "business_status",
    "parking", "payment", "accessibility", "talabat_source_url",
}
LIST_FIELDS = {"types", "hours", "delivery_platforms_urls"}
NUMERIC_FIELDS = {"lat", "lng", "rating", "talabat_rating"}
INTEGER_FIELDS = {"rowIndex", "user_rating_count", "talabat_review_count"}


def is_present(value: Any) -> bool:
    return value is not None and value != "" and value != []


def validate_rows(rows: Any) -> dict[str, Any]:
    errors: list[str] = []
    missing_key_counts = {field: 0 for field in CANONICAL_FIELDS}
    field_coverage = {field: 0 for field in CANONICAL_FIELDS}
    seen_ids: set[str] = set()
    seen_indexes: set[int] = set()
    extra_key_rows = 0

    if not isinstance(rows, list):
        return {
            "valid": False,
            "rowCount": 0,
            "uniqueIds": 0,
            "fieldCount": len(CANONICAL_FIELDS),
            "missingKeyCounts": missing_key_counts,
            "fieldCoverage": field_coverage,
            "errors": ["Input must be a JSON array of canonical restaurant objects."],
        }

    for row_number, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            errors.append(f"row {row_number}: expected an object")
            continue

        missing = FIELD_SET - row.keys()
        extra = row.keys() - FIELD_SET
        for field in missing:
            missing_key_counts[field] += 1
        if missing:
            errors.append(f"row {row_number}: missing keys {', '.join(sorted(missing))}")
        if extra:
            extra_key_rows += 1
            errors.append(f"row {row_number}: unexpected keys {', '.join(sorted(extra))}")

        for field in FIELD_SET.intersection(row):
            if is_present(row[field]):
                field_coverage[field] += 1

        for field in STRING_FIELDS.intersection(row):
            value = row[field]
            if value is not None and not isinstance(value, str):
                errors.append(f"row {row_number}: {field} must be a string or null")
        for field in BOOLEAN_FIELDS.intersection(row):
            value = row[field]
            if value is not None and not isinstance(value, bool):
                errors.append(f"row {row_number}: {field} must be a boolean or null")
        for field in LIST_FIELDS.intersection(row):
            value = row[field]
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                errors.append(f"row {row_number}: {field} must be an array of strings")
        for field in NUMERIC_FIELDS.intersection(row):
            value = row[field]
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
                errors.append(f"row {row_number}: {field} must be a finite number or null")
        for field in INTEGER_FIELDS.intersection(row):
            value = row[field]
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
                errors.append(f"row {row_number}: {field} must be an integer or null")

        if row.get("rowIndex") is not None:
            index = row["rowIndex"]
            if isinstance(index, int) and not isinstance(index, bool):
                if index in seen_indexes:
                    errors.append(f"row {row_number}: duplicate rowIndex {index}")
                seen_indexes.add(index)
        place_id = row.get("id")
        if isinstance(place_id, str):
            if place_id in seen_ids:
                errors.append(f"row {row_number}: duplicate id {place_id}")
            seen_ids.add(place_id)
        for field in ("id", "restaurantName"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                errors.append(f"row {row_number}: {field} must be a non-empty string")

        delivery = row.get("delivery_platforms")
        if not isinstance(delivery, dict) or delivery != {"talabat": delivery.get("talabat")} or delivery.get("talabat") not in {"yes", "no"}:
            errors.append(f"row {row_number}: delivery_platforms must be {{'talabat': 'yes'|'no'}}")

        rating = row.get("rating")
        if rating is not None and isinstance(rating, (int, float)) and not isinstance(rating, bool) and not 0 <= rating <= 5:
            errors.append(f"row {row_number}: rating must be between 0 and 5")
        if row.get("user_rating_count") is not None and isinstance(row["user_rating_count"], int) and row["user_rating_count"] < 0:
            errors.append(f"row {row_number}: user_rating_count cannot be negative")

    return {
        "valid": not errors,
        "rowCount": len(rows),
        "uniqueIds": len(seen_ids),
        "fieldCount": len(CANONICAL_FIELDS),
        "rowsWithUnexpectedKeys": extra_key_rows,
        "missingKeyCounts": missing_key_counts,
        "fieldCoverage": field_coverage,
        "errors": errors[:100],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", help="Canonical restaurant JSON file")
    args = parser.parse_args()

    try:
        rows = json.loads(Path(args.input).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        print(json.dumps({"valid": False, "errors": [str(error)]}, indent=2))
        return 2

    report = validate_rows(rows)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
