#!/usr/bin/env python3
"""Step 1: free, offline fixes. Only fills nulls with high-precision derivations; tags each in `derived_fields`."""
import json, re, sys, collections
src, dst = sys.argv[1], sys.argv[2]
rows = json.load(open(src, encoding="utf-8"))
AR = re.compile(r"[\u0600-\u06FF]+(?:[\s\u0600-\u06FF()\-]*[\u0600-\u06FF])?")
T = lambda r: set(r.get("types") or []) | {r.get("primary_type")}
RULES = {  # field -> place types that imply True (never infer False)
    "serves_coffee": {"cafe", "coffee_shop", "tea_house", "coffee_roastery", "cat_cafe"},
    "serves_dessert": {"bakery", "ice_cream_shop", "dessert_shop", "dessert_restaurant", "confectionery", "candy_store"},
    "serves_vegetarian": {"vegetarian_restaurant", "vegan_restaurant"},
    "good_for_watching_sports": {"sports_bar"},
}
ACC = {"wheelchair accessible parking": "acc_parking", "wheelchair accessible entrance": "acc_entrance",
       "wheelchair accessible restroom": "acc_restroom", "wheelchair accessible seating": "acc_seating"}
n = collections.Counter()
for r in rows:
    d = []
    # Talabat: "no" only ever meant "not matched" -> unknown
    dp = r.get("delivery_platforms") or {}
    if dp.get("talabat") == "no":
        r["delivery_platforms"] = {"talabat": "unknown"}; n["talabat_no->unknown"] += 1
    elif dp.get("talabat") == "yes" and r.get("delivery") is None:
        r["delivery"] = True; d.append("delivery"); n["delivery_from_talabat"] += 1
    for f, types in RULES.items():
        if r.get(f) is None and T(r) & types:
            r[f] = True; d.append(f); n[f] += 1
    if r.get("addr_area") == "الدوحة":
        r["addr_area"] = "Doha"; n["area_doha"] += 1
    if r.get("name_ar") is None:
        m = AR.findall(r.get("restaurantName") or "")
        if m:
            r["name_ar"] = max(m, key=len).strip("() "); d.append("name_ar"); n["name_ar"] += 1
    # accessibility: export keeps only TRUE items, so absent = unknown (null), never false
    items = {x.strip() for x in (r.get("accessibility") or "").split(";") if x.strip()}
    for label, col in ACC.items():
        r[col] = True if label in items else None
    if d: r["derived_fields"] = d
json.dump(rows, open(dst, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print(dict(n))
