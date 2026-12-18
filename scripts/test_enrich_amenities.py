from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import enrich_amenities as enrichment


class FakeResponse:
    def __init__(self, status_code: int, body: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._body = body or {}
        self.text = text
        self.headers: dict[str, str] = {}

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, outscraper_status: int | None = None):
        self.outscraper_status = outscraper_status
        self.posts = 0

    def get(self, url, **kwargs):
        return FakeResponse(
            200,
            {
                "id": "ChIJ_test_restaurant",
                "outdoorSeating": False,
                "takeout": True,
                "priceLevel": "PRICE_LEVEL_MODERATE",
                "priceRange": {
                    "startPrice": {"currencyCode": "QAR", "units": 30},
                    "endPrice": {"currencyCode": "QAR", "units": 60},
                },
                "parkingOptions": {"freeParkingLot": True},
            },
        )

    def post(self, url, **kwargs):
        self.posts += 1
        return FakeResponse(self.outscraper_status or 200, text="Unauthorized")


class AmenitiesEnrichmentTests(unittest.TestCase):
    def test_google_mapping_preserves_false_and_normalizes_price_and_options(self):
        fields = enrichment.google_to_fields({
            "outdoorSeating": False,
            "priceLevel": "PRICE_LEVEL_MODERATE",
            "priceRange": {"startPrice": {"currencyCode": "QAR", "units": 30}},
            "parkingOptions": {"freeParkingLot": True},
        })
        self.assertIs(fields["outdoor_seating"], False)
        self.assertEqual(fields["price_band"], "$$")
        self.assertEqual(fields["price_range"], "QAR 30+")
        self.assertEqual(fields["parking"], "free parking lot")

    def test_invalid_mask_field_is_identified_from_google_error(self):
        field = enrichment._parse_invalid_field("Unknown field: servesBreakfast", set(enrichment.G_MASK_CORE + enrichment.G_MASK_EXTRAS))
        self.assertEqual(field, "servesBreakfast")

    def test_merge_never_overwrites_non_empty_input_and_google_wins_for_empty_values(self):
        source = {"outdoor_seating": True, "price_band": None, "payment": ""}
        merged, metadata = enrichment.merge_row(
            source,
            {"outdoor_seating": False, "price_band": "$$", "payment": "accepts credit cards"},
            {"outdoor_seating": False, "price_band": "$$$", "payment": "accepts cash only"},
        )
        self.assertIs(merged["outdoor_seating"], True)
        self.assertEqual(merged["price_band"], "$$")
        self.assertEqual(merged["payment"], "accepts credit cards")
        self.assertEqual(metadata["sources"]["price_band"], "google")

    def test_default_run_enriches_google_and_skips_outscraper_without_cache_growth(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            input_path = root / "restaurants.json"
            work_dir = root / "work"
            input_path.write_text(json.dumps([{
                "id": "ChIJ_test_restaurant",
                "restaurantName": "Test Restaurant",
                "outdoor_seating": True,
            }]), encoding="utf-8")
            session = FakeSession()

            with patch.dict(os.environ, {"GOOGLE_PLACES_API_KEY": "test-google-key"}, clear=True):
                code = enrichment.main(
                    ["--input", str(input_path), "--workdir", str(work_dir)],
                    session_factory=lambda: session,
                )

            report = json.loads((work_dir / "report.json").read_text(encoding="utf-8"))
            enriched = json.loads(input_path.with_suffix(".enriched.json").read_text(encoding="utf-8"))
            google_cache = [json.loads(line) for line in (work_dir / "google.jsonl").read_text(encoding="utf-8").splitlines()]

            self.assertEqual(code, 0)
            self.assertEqual(report["outscraper_status"], "skipped:disabled by default")
            self.assertTrue(all(count == 0 for count in report["from_outscraper"].values()))
            self.assertEqual(report["outscraper_errors"], 0)
            self.assertEqual(enriched[0]["price_band"], "$$")
            self.assertIs(enriched[0]["outdoor_seating"], True)
            self.assertEqual(len(google_cache), 1)
            self.assertFalse((work_dir / "outscraper.jsonl").exists())
            self.assertEqual(session.posts, 0)

    def test_outscraper_401_is_soft_and_does_not_write_failed_cache_rows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            input_path = root / "restaurants.json"
            work_dir = root / "work"
            input_path.write_text(json.dumps([{"id": "ChIJ_test_restaurant"}]), encoding="utf-8")
            session = FakeSession(outscraper_status=401)

            with patch.dict(os.environ, {
                "GOOGLE_PLACES_API_KEY": "test-google-key",
                "OUTSCRAPER_API_KEY": "invalid-test-key",
            }, clear=True):
                code = enrichment.main(
                    ["--input", str(input_path), "--workdir", str(work_dir), "--use-outscraper"],
                    session_factory=lambda: session,
                )

            report = json.loads((work_dir / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(code, 0)
            self.assertEqual(report["outscraper_status"], "skipped:Outscraper 401")
            self.assertFalse((work_dir / "outscraper.jsonl").exists())
            self.assertEqual(report["outscraper_errors"], 0)

    def _run(self, rows, extra_args, env=None):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            input_path = root / "r.json"
            work_dir = root / "work"
            input_path.write_text(json.dumps(rows), encoding="utf-8")

            class CountingSession(FakeSession):
                def __init__(self):
                    super().__init__()
                    self.gets = 0

                def get(self, url, **kwargs):
                    self.gets += 1
                    return super().get(url, **kwargs)

            session = CountingSession()
            with patch.dict(os.environ, env or {"GOOGLE_PLACES_API_KEY": "k"}, clear=True):
                code = enrichment.main(["--input", str(input_path), "--workdir", str(work_dir)] + extra_args,
                                       session_factory=lambda: session)
            self.assertEqual(code, 0)
            return session, json.loads((work_dir / "report.json").read_text(encoding="utf-8"))

    def test_google_skips_populated_rows_by_default(self):
        populated = {"id": "pop", **{f: True for f in enrichment.BOOL_FIELDS[:5]}}
        sparse = {"id": "sp"}
        session, _ = self._run([populated, sparse], [])
        self.assertEqual(session.gets, 1)

    def test_google_all_fetches_populated_rows(self):
        populated = {"id": "pop", **{f: True for f in enrichment.BOOL_FIELDS[:5]}}
        session, _ = self._run([populated, {"id": "sp"}], ["--google-all"])
        self.assertEqual(session.gets, 2)

    def test_only_sparse_restricts_selection_and_respects_threshold(self):
        three = {"id": "three", **{f: True for f in enrichment.BOOL_FIELDS[:3]}}
        two = {"id": "two", **{f: True for f in enrichment.BOOL_FIELDS[:2]}}
        session, report = self._run([three, two, {"id": "zero"}], ["--only-sparse"])
        self.assertEqual(session.gets, 2)  # two + zero
        self.assertEqual(report["rows_processed"], 2)
        session, _ = self._run([three, two, {"id": "zero"}], ["--only-sparse", "--sparse-max-filled", "3"])
        self.assertEqual(session.gets, 3)


    def test_accessibility_is_tri_state_and_google_wins(self):
        g = enrichment.google_acc({"accessibilityOptions": {"wheelchairAccessibleEntrance": True, "wheelchairAccessibleParking": False}})
        self.assertEqual(g, {"acc_parking": False, "acc_entrance": True, "acc_restroom": None, "acc_seating": None})
        o = enrichment.about_acc({"Accessibility": {"Wheelchair accessible entrance": False, "Wheelchair accessible toilet": True}})
        self.assertEqual(o["acc_restroom"], True)
        vals, src = enrichment.merge_acc(g, o)
        self.assertIs(vals["acc_entrance"], True)      # google wins over outscraper False
        self.assertIs(vals["acc_restroom"], True)      # outscraper fills Google's silence
        self.assertIsNone(vals["acc_seating"])
        self.assertEqual(src["acc_restroom"], "outscraper")
        self.assertIsNone(enrichment.google_acc({})["acc_parking"])

    def test_run_writes_accessibility_detail_to_sidecar(self):
        class S(FakeSession):
            def get(self, url, **kw):
                return FakeResponse(200, {"id": "x", "accessibilityOptions": {"wheelchairAccessibleEntrance": True}})
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); inp = root / "r.json"
            inp.write_text(json.dumps([{"id": "x"}]), encoding="utf-8")
            with patch.dict(os.environ, {"GOOGLE_PLACES_API_KEY": "k"}, clear=True):
                enrichment.main(["--input", str(inp), "--workdir", str(root / "w")], session_factory=S)
            extra = json.loads((root / "w" / "amenities_extra.json").read_text(encoding="utf-8"))
            self.assertIs(extra["x"]["accessibility_detail"]["acc_entrance"], True)
            self.assertIsNone(extra["x"]["accessibility_detail"]["acc_parking"])


if __name__ == "__main__":
    unittest.main()
