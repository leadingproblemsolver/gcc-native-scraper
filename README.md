# Krave Qatar restaurant data pipeline

## Generate and enrich canonical batches

The browser generator searches Qatar in bounded 20-query chunks, filters non-food/out-of-bounds/incomplete candidates, and checkpoints each completed chunk in IndexedDB.
 Interrupted runs can resume from the saved cursor; already stored restaurants are excluded using the same stable ID/name/location/phone keys across chunks. Downloaded JSON and CSV use the field order and keys from `lib/restaurant-fields.json`; unavailable facts remain null rather than being inferred.

Set `SERPER_API_KEY` in the Vercel project to use the in-app generator (up to 5,000 new rows per run). Exports are assembled in the browser, so the flow does not depend on writable serverless filesystems. Google amenity and price enrichment is a separate resumable CLI stage:

```bash
python -m pip install -r requirements.txt
python scripts/validate_restaurants.py output/qatar-restaurants-1000.json
Set-Path GOOGLE_PLACES_API_KEY=AIzaSyB76O6U_Dwuy646deVef7gw5RpeNETY5Xo
python scripts/enrich_amenities.py --input output/qatar-restaurants-1000.json --pilot 3000
python scripts/validate_restaurants.py output/qatar-restaurants-1000.enriched.json
```

The enrichment script preserves non-empty canonical values, caches each Google response before merging, leaves unavailable fields empty, and keeps Outscraper disabled unless `--use-outscraper` is passed. Review Google Maps Platform terms and attribution requirements before retaining or redistributing Places content.

## Verification

Run the TypeScript and Python regression suites with `pnpm test:all`. The Python validator checks exact canonical keys, duplicate IDs/indexes, field types, and per-field coverage without needing API credentials.

## Delivery integrations

## Secrets

Set `APIFY_TOKEN` and `RAPIDAPI_KEY` as server-side environment variables in the Vercel project. Do not prefix either variable with `NEXT_PUBLIC_`. `.env.example` lists the required names without values.

## Talabat Qatar batch client

This uses the Apify Python client with the `lentic_clockss/talabat-scraper` actor. It starts with area discovery, then a one-area proof of concept; it does not launch a full-country scrape by default. The first discovery run showed that this community actor ignores `maxTotalChargeUsd`, so the client caps `maxResults` locally using the supplied estimate of $0.003 per row. This is an estimated row budget, not a guaranteed bill ceiling if the actor separately charges for enrichment.

```bash
python -m pip install -r requirements.txt
python scripts/talabat_scraper.py discover --max-charge-usd 0.50
python scripts/talabat_scraper.py area --area-id AREA_ID --area-slug AREA_SLUG --max-results 20 --max-enrich 5 --max-charge-usd 0.50
```

Use the `areas` array from `talabat-qatar-areas.json` for the area IDs and slugs. The area run writes a JSON file containing grouped `places` and `raw_rows`; import that JSON in the Qatar Delivery Platforms panel. Each run has an explicit maximum actor charge. The community actor is unverified, so manually check its area list and several restaurant URLs before scaling. Full coverage should be a separate, deliberate run with an adjusted budget.

## Ninja Saudi Arabia

When the Delivery Platforms country is set to Saudi Arabia, the UI calls `/api/ninja`. Enter a path documented by the RapidAPI listing and a JSON object of query parameters. The route fixes the upstream host, keeps `RAPIDAPI_KEY` server-side, times out after 15 seconds, forwards upstream status errors, and caches successful responses in memory for 60 seconds per runtime instance. The in-memory cache is best-effort on serverless deployments; it is not shared between instances.

The RapidAPI listing's endpoint schema is not included in this repository, so the UI intentionally accepts the endpoint path and parameter names instead of guessing them. Imported Talabat rows currently use the existing browser-local IndexedDB store, not the Neon tables.

## Data pipeline (Krave Qatar restaurants)

Canonical schema: `lib/restaurant-canonical.json` (50 fields, grouped).

1. `scripts/derive_fixes.py <export.json> <step1.json>` — offline, high-precision fixes only (Talabat "no"→"unknown", type-implied amenities, `name_ar` split, `addr_area` normalisation). Derived cells are tagged in `derived_fields`.
2. `scripts/enrich_amenities.py --input <step1.json> --only-sparse [--pilot N] [--use-outscraper]` — Google Places (New) first, Outscraper optional. Never overwrites existing values, never infers false-by-absence. Google skips already-populated rows unless `--google-all`.
3. `scripts/build_final.py <in.json> lib/restaurant-canonical.json <out> <sidecar> <report>` — projects rows onto the canonical keys; non-canonical data (`acc_*`, `derived_fields`, original Arabic `addr_area`) goes to the sidecar.

Current `output/krave-qatar.final.json` is step 1 only (steps 2–3 not yet run).
