#!/usr/bin/env python3
"""Final step: project a step-N JSON onto the canonical schema.

  python build_final.py <in.json> <canonical.json> <out.json> <sidecar.json> <report.json>

* out.json     : every row has exactly the canonical keys, in canonical order. Nothing invented.
* sidecar.json : {id: {...}} non-canonical data (acc_* tri-state, derived_fields, original addr_area).
* report.json  : fill rate per canonical field + checks.
"""
import json, re, sys, collections
src, canon_p, dst, side_p, rep_p = sys.argv[1:6]
rows = json.load(open(src, encoding="utf-8"))
canon = json.load(open(canon_p, encoding="utf-8"))
order = [k for g in canon.values() for k in g]
AR = re.compile(r"[\u0600-\u06FF]")
# Arabic addr_area -> English, using spellings already present in the data. Applied only on exact match.
AREA = {"الخور": "Al Khor", "لوسيل": "Lusail", "الوكرة": "Al Wakrah", "أم صلال": "Umm Salal",
        "مسيعيد": "Mesaieed", "بركة العوامر": "Barkat Al Awamer", "الريان": "Al Rayyan", "كتارا": "Katara"}
def area_key(a): return re.sub(r"[\u200e\u200f،,]", "", a).replace("عل", "").strip() if a.startswith("أم صلال") else re.sub(r"[\u200e\u200f،,]", "", a).strip()
out, side, mapped = [], {}, collections.Counter()
for r in rows:
    n = dict(r)
    extra = {k: r[k] for k in ("acc_parking", "acc_entrance", "acc_restroom", "acc_seating") if r.get(k) is not None}
    der = list(r.get("derived_fields") or [])
    a = n.get("addr_area")
    if isinstance(a, str) and AR.search(a):
        k = area_key(a)
        if k in AREA:
            extra["addr_area_original"] = a; n["addr_area"] = AREA[k]; der.append("addr_area"); mapped[AREA[k]] += 1
    if der: extra["derived_fields"] = der
    if extra: side[r["id"]] = extra
    out.append({k: n.get(k) for k in order})
json.dump(out, open(dst, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
json.dump(side, open(side_p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
empty = lambda v: v in (None, "", [], {})
left_ar = sum(1 for r in out if isinstance(r["addr_area"], str) and AR.search(r["addr_area"]))
rep = {"rows": len(out), "canonical_fields": len(order),
       "unique_ids": len({r["id"] for r in out}),
       "key_order_ok": all(list(r) == order for r in out),
       "addr_area_arabic_mapped": dict(mapped), "addr_area_arabic_remaining": left_ar,
       "fill": {g: {k: sum(1 for r in out if not empty(r[k])) for k in ks} for g, ks in canon.items()}}
json.dump(rep, open(rep_p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print(json.dumps({k: v for k, v in rep.items() if k != "fill"}, ensure_ascii=False))
