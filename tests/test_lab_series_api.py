import os
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from fastapi.testclient import TestClient

os.environ.setdefault("WEB_USERNAME", "test-admin")
os.environ.setdefault("WEB_PASSWORD", "test-password-for-unit-tests")
os.environ.setdefault("WEB_SESSION_SECRET", "unit-test-session-secret-with-more-than-32-chars")
os.environ.setdefault("DEMO_USERNAME", "test")
os.environ.setdefault("DEMO_PASSWORD", "test")

import assistant_routes
import lab_series
import webapp


def _lab_rows():
    return [
        {"id": 1, "name": "ОАК", "kind": "лабораторный отчёт", "date": "2026-04-10",
         "analysis": {"lab_results": [
             {"name": "Гемоглобин", "value": "115", "unit": "г/л", "page": 1, "source": "Гемоглобин 115 г/л"},
             {"name": "hb", "value": "120", "unit": "g/L", "page": 1, "source": "Hb 120 g/L"},
             {"name": "Гемоглобин", "value": "1.2", "unit": "g/dL", "page": 1, "source": "Hb 1.2 g/dL"},
             {"name": "Ферритин", "value": "<5", "unit": "мкг/л", "page": 1, "source": "Ферритин <5 мкг/л"},
             {"name": "", "value": "12", "unit": "g/L", "page": 1},
             {"name": "Гемоглобин", "value": "не число", "unit": "г/л", "page": 1},
         ]}},
        {"id": 2, "name": "ОАК копия", "kind": "лабораторный отчёт", "date": "2026-04-10",
         "analysis": {"lab_results": [
             {"name": "Гемоглобин", "value": "115", "unit": "г/л", "page": 1, "source": "Гемоглобин 115 г/л (копия)"},
         ]}},
        {"id": 3, "name": "Биохимия", "kind": "лабораторный отчёт", "date": "2026-05-02",
         "analysis": {"lab_results": [
             {"name": "глюкоза", "value": "5.5", "unit": "mmol/L", "page": 1},
             {"name": "Glucose", "value": "100", "unit": "mg/dL", "page": 1},
         ]}},
        {"id": 4, "name": "Пустой", "kind": "лабораторный отчёт", "date": "2026-06-01",
         "analysis": {}},
        {"id": 5, "name": "Битый", "kind": "лабораторный отчёт", "date": "2026-06-02",
         "analysis": {"lab_results": None}},
    ]


@contextmanager
def _patch_lab_access(family_ids=(1,), patient="Саша", patients=None, role="owner", family=None):
    families = [{"id": int(fid)} for fid in family_ids]
    family_obj = family if family is not None else {"id": int(family_ids[0]) if family_ids else 0}
    with patch.object(assistant_routes.tenancy, "families_for_user", return_value=families), \
         patch.object(assistant_routes.db, "patients", return_value=patients if patients is not None else [patient]), \
         patch.object(webapp, "is_demo_user", return_value=False), \
         patch.object(assistant_routes.tenancy, "role_for_user", return_value=role), \
         patch.object(assistant_routes.tenancy, "get_family", return_value=family_obj):
        yield


class LabSeriesBuilderTests(unittest.TestCase):
    def test_alias_merges_to_canonical_analyte_and_display(self):
        groups = {g["analyte"]: g for g in lab_series.build_lab_series(_lab_rows())}
        self.assertIn("hemoglobin", groups)
        self.assertEqual(groups["hemoglobin"]["analyte_display"], "Гемоглобин")
        self.assertTrue(groups["hemoglobin"]["registry"])

    def test_unregistered_analyte_is_never_merged(self):
        rows = [{"id": 1, "name": "A", "kind": "k", "date": "2026-01-01",
                 "analysis": {"lab_results": [
                     {"name": "белок", "value": "70", "unit": "g/L"},
                     {"name": "белок общий", "value": "71", "unit": "g/L"},
                 ]}}]
        keys = [(g["analyte"], g["unit"]) for g in lab_series.build_lab_series(rows)]
        self.assertEqual(keys, [("белок", "g/L"), ("белок общий", "g/L")])

    def test_safe_explicit_unit_conversion_merges_into_canonical_unit(self):
        hemoglobin = next(g for g in lab_series.build_lab_series(_lab_rows())
                          if g["analyte"] == "hemoglobin" and g["unit"] == "g/L")
        values = [e["value"] for e in hemoglobin["series"]]
        numerics = [e["numeric"] for e in hemoglobin["series"]]
        self.assertEqual(sorted(values), sorted(["115", "120", "1.2", "115"]))
        self.assertEqual(sorted(numerics), sorted([115.0, 120.0, 12.0, 115.0]))
        self.assertTrue(all(e["unit"] == "g/L" for e in hemoglobin["series"]))

    def test_unknown_unit_is_not_converted_or_merged(self):
        groups = lab_series.build_lab_series(_lab_rows())
        glucose_groups = [g for g in groups if g["analyte"] == "glucose"]
        units = {g["unit"] for g in glucose_groups}
        self.assertIn("mmol/L", units)
        self.assertIn("mg/dL", units)
        mg = next(g for g in glucose_groups if g["unit"] == "mg/dL")
        self.assertEqual(mg["series"][0]["numeric"], 100.0)
        self.assertEqual(mg["series"][0]["value"], "100")
        self.assertTrue(mg["registry"])

    def test_multiple_distinct_results_per_date_retained_and_duplicates_marked(self):
        hemoglobin = next(g for g in lab_series.build_lab_series(_lab_rows())
                          if g["analyte"] == "hemoglobin" and g["unit"] == "g/L")
        entries = hemoglobin["series"]
        self.assertEqual(len(entries), 4)
        on_date = [e for e in entries if e["date"] == "2026-04-10"]
        self.assertEqual(len(on_date), 4)
        self.assertEqual({e["numeric"] for e in on_date}, {115.0, 120.0, 12.0})
        dup_flags = [e["duplicate"] for e in on_date]
        self.assertEqual(dup_flags.count(True), 1)
        self.assertEqual(dup_flags.count(False), 3)
        qualitative_group = next(g for g in lab_series.build_lab_series(_lab_rows())
                                 if g["analyte"] == "hemoglobin" and g["unit"] == "г/л")
        self.assertEqual(qualitative_group["series"][0]["value"], "не число")
        self.assertIsNone(qualitative_group["series"][0]["numeric"])
        repeated = [e for e in on_date if e["value"] == "115" and e["document_id"] == 2]
        self.assertEqual(len(repeated), 1)
        self.assertTrue(repeated[0]["duplicate"])

    def test_source_date_falls_back_to_item_date(self):
        rows = [{"id": 10, "name": "D", "kind": "k", "date": "02.05.2026",
                 "analysis": {"lab_results": [
                     {"name": "Гемоглобин", "value": "130", "unit": "г/л", "date": "01.01.2000"},
                 ]}}]
        groups = lab_series.build_lab_series(rows)
        self.assertEqual(groups[0]["series"][0]["date"], "02.05.2026")

        rows2 = [{"id": 11, "name": "D", "kind": "k", "date": "",
                  "analysis": {"lab_results": [
                      {"name": "Гемоглобин", "value": "130", "unit": "г/л", "date": "2026-07-01"},
                  ]}}]
        groups2 = lab_series.build_lab_series(rows2)
        self.assertEqual(groups2[0]["series"][0]["date"], "2026-07-01")

    def test_malformed_rows_are_dropped_never_raise(self):
        rows = _lab_rows() + [
            {"id": 6, "name": "Нет analysis", "kind": "k", "date": "2026-01-01"},
            {"id": 7, "name": "None analysis", "kind": "k", "date": "2026-01-01", "analysis": None},
            {"id": 8, "name": "Нет списка", "kind": "k", "date": "2026-01-01", "analysis": {"lab_results": None}},
        ]
        groups = lab_series.build_lab_series(rows)
        self.assertIn("hemoglobin", {g["analyte"] for g in groups})
        for g in groups:
            for e in g["series"]:
                self.assertTrue(e["numeric"] is None or isinstance(e["numeric"], float))

    def test_qualitative_and_censored_results_are_retained_without_numeric_plot_values(self):
        rows = [{"id": 90, "name": "ОАМ", "kind": "лабораторный отчёт", "date": "2026-06-01",
                 "analysis": {"lab_results": [
                     {"name": "Белок", "value": "отрицательно", "unit": ""},
                     {"name": "Эритроциты", "value": "<5", "unit": "в п/зр"},
                 ]}}]
        groups = lab_series.build_lab_series(rows)
        values = {e["value"]: e["numeric"] for g in groups for e in g["series"]}
        self.assertEqual(values, {"отрицательно": None, "<5": None})

    def test_analyte_filter_accepts_alias(self):
        groups = lab_series.build_lab_series(_lab_rows(), analyte="hb")
        self.assertEqual({g["analyte"] for g in groups}, {"hemoglobin"})

    def test_analyte_filter_matches_display_and_canonical_key(self):
        groups = lab_series.build_lab_series(_lab_rows(), analyte="Гемоглобин")
        self.assertEqual({g["analyte"] for g in groups}, {"hemoglobin"})
        groups = lab_series.build_lab_series(_lab_rows(), analyte="hemoglobin")
        self.assertEqual({g["analyte"] for g in groups}, {"hemoglobin"})

    def test_unit_filter_matches_effective_unit(self):
        groups = lab_series.build_lab_series(_lab_rows(), unit="mmol/L")
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["analyte"], "glucose")
        self.assertEqual(groups[0]["unit"], "mmol/L")

    def test_unknown_unit_filter_matches_nothing_but_still_safe(self):
        groups = lab_series.build_lab_series(_lab_rows(), unit="zzz")
        self.assertEqual(groups, [])

    def test_ambiguous_alias_guard_refuses_to_merge(self):
        conflicting = {
            "a": {"display": "A", "aliases": ["общий"], "canonical_unit": "g/L", "units": {"g/l": 1.0}},
            "b": {"display": "B", "aliases": ["общий"], "canonical_unit": "g/L", "units": {"g/l": 1.0}},
        }
        with self.assertRaises(RuntimeError):
            lab_series._build_alias_map(conflicting)

    def test_distinct_aliases_build_unique_map(self):
        alias_map = lab_series._build_alias_map(lab_series.ANALYTE_REGISTRY)
        self.assertEqual(alias_map[lab_series._norm_key("hb")], "hemoglobin")
        self.assertEqual(alias_map[lab_series._norm_key("Hb")], "hemoglobin")
        self.assertEqual(alias_map[lab_series._norm_key("ferritin")], "ferritin")

    def test_empty_rows_return_empty_list(self):
        self.assertEqual(lab_series.build_lab_series([]), [])
        self.assertEqual(lab_series.build_lab_series(None), [])
        self.assertEqual(lab_series.list_analytes([]), [])

    def test_series_entries_retain_source_and_line(self):
        groups = lab_series.build_lab_series(_lab_rows())
        hemoglobin = next(g for g in groups if g["analyte"] == "hemoglobin" and g["unit"] == "g/L")
        entry = next(e for e in hemoglobin["series"] if e["document_id"] == 1 and e["value"] == "115")
        self.assertEqual(entry["source"]["document_id"], 1)
        self.assertEqual(entry["source"]["name"], "ОАК")
        self.assertEqual(entry["source"]["date"], "2026-04-10")
        self.assertEqual(entry["source_line"], "Гемоглобин 115 г/л")


class LabSeriesApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(webapp.app, base_url="https://archive.example")
        self.original_overrides = dict(webapp.app.dependency_overrides)
        webapp.app.dependency_overrides[webapp.current_user] = lambda: 123

    def tearDown(self):
        webapp.app.dependency_overrides.clear()
        webapp.app.dependency_overrides.update(self.original_overrides)

    def test_lab_series_returns_patient_scoped_series(self):
        rows = _lab_rows()
        with _patch_lab_access(), patch.object(assistant_routes.db, "search", return_value=rows) as search:
            response = self.client.get("/api/lab-series?family_id=1&patient=Саша")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["family_id"], 1)
        self.assertEqual(body["patient"], "Саша")
        self.assertIn("analytes", body)
        self.assertIn("analyte_keys", body)
        search.assert_called_once_with(1, "Саша", "", limit=None)

    def test_lab_series_includes_history_beyond_previous_1000_document_cap(self):
        rows = [
            {"id": i, "name": f"ОАК {i}", "kind": "лабораторный отчёт", "date": f"2026-01-{(i % 28) + 1:02d}",
             "analysis": {"lab_results": [{"name": "Гемоглобин", "value": str(100 + (i % 20)), "unit": "г/л"}]}}
            for i in range(1, 1102)
        ]
        with _patch_lab_access(), patch.object(assistant_routes.db, "search", return_value=rows) as search:
            response = self.client.get("/api/lab-series?family_id=1&patient=Саша")
        self.assertEqual(response.status_code, 200, response.text)
        search.assert_called_once_with(1, "Саша", "", limit=None)
        body = response.json()
        self.assertEqual(len(body["analytes"][0]["series"]), 1101)
        self.assertEqual(len(body["series"][0]["points"]), 1101)

    def test_lab_series_analyte_and_unit_filters_are_forwarded(self):
        rows = _lab_rows()
        with _patch_lab_access(), patch.object(assistant_routes.db, "search", return_value=rows) as search:
            response = self.client.get("/api/lab-series?family_id=1&patient=Саша&analyte=hemoglobin&unit=g/L")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual({g["analyte"] for g in body["analytes"]}, {"hemoglobin"})
        self.assertTrue(all(g["unit"] == "g/L" for g in body["analytes"]))
        search.assert_called_once_with(1, "Саша", "", limit=None)

    def test_lab_series_denies_family_outside_membership(self):
        rows = _lab_rows()
        with _patch_lab_access(family_ids=(1,)), patch.object(assistant_routes.db, "search", return_value=rows) as search:
            response = self.client.get("/api/lab-series?family_id=2&patient=Саша")
        self.assertEqual(response.status_code, 403, response.text)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        search.assert_not_called()

    def test_lab_series_rejects_patient_not_in_family(self):
        rows = _lab_rows()
        with _patch_lab_access(patients=["Маша"]), patch.object(assistant_routes.db, "search", return_value=rows) as search:
            response = self.client.get("/api/lab-series?family_id=1&patient=Саша")
        self.assertEqual(response.status_code, 400, response.text)
        search.assert_not_called()

    def test_lab_series_handles_malformed_rows_without_crash(self):
        rows = [{"id": 1, "name": "Битый", "kind": "k", "date": "2026-01-01", "analysis": None}]
        with _patch_lab_access(), patch.object(assistant_routes.db, "search", return_value=rows):
            response = self.client.get("/api/lab-series?family_id=1&patient=Саша")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["analytes"], [])

    def test_lab_series_missing_patient_returns_client_error_never_500(self):
        response = self.client.get("/api/lab-series?family_id=1")
        self.assertIn(response.status_code, (403, 404, 422))
        response = self.client.get("/api/lab-series?patient=Саша")
        self.assertIn(response.status_code, (403, 404, 422))


class LabSeriesCrossFamilyIsolationTests(unittest.TestCase):
    """Series data must never leak across family boundaries via the API."""

    def setUp(self):
        self.client = TestClient(webapp.app, base_url="https://archive.example")
        self.original_overrides = dict(webapp.app.dependency_overrides)
        webapp.app.dependency_overrides[webapp.current_user] = lambda: 123

    def tearDown(self):
        webapp.app.dependency_overrides.clear()
        webapp.app.dependency_overrides.update(self.original_overrides)

    def test_foreign_family_query_never_reads_rows(self):
        foreign_rows = [{"id": 999, "name": "Secret", "kind": "k", "date": "2026-01-01",
                         "analysis": {"lab_results": [{"name": "Гемоглобин", "value": "999", "unit": "г/л"}]}}]
        with _patch_lab_access(family_ids=(1,)), patch.object(assistant_routes.db, "search", return_value=foreign_rows) as search:
            response = self.client.get("/api/lab-series?family_id=2&patient=Саша")
        self.assertEqual(response.status_code, 403, response.text)
        search.assert_not_called()

    def test_allowed_family_reads_only_its_own_rows(self):
        allowed_rows = [{"id": 1, "name": "ОАК", "kind": "k", "date": "2026-04-10",
                         "analysis": {"lab_results": [{"name": "Гемоглобин", "value": "115", "unit": "г/л"}]}}]
        with _patch_lab_access(family_ids=(1,)), patch.object(assistant_routes.db, "search", return_value=allowed_rows) as search:
            response = self.client.get("/api/lab-series?family_id=1&patient=Саша")
        self.assertEqual(response.status_code, 200, response.text)
        search.assert_called_once_with(1, "Саша", "", limit=None)
        self.assertEqual(response.json()["analytes"][0]["series"][0]["numeric"], 115.0)


if __name__ == "__main__":
    unittest.main()
