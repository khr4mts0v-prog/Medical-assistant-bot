import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

os.environ.setdefault("WEB_USERNAME", "test-admin")
os.environ.setdefault("WEB_PASSWORD", "test-password-for-unit-tests")
os.environ.setdefault("WEB_SESSION_SECRET", "unit-test-session-secret-with-more-than-32-chars")
os.environ.setdefault("DEMO_USERNAME", "test")
os.environ.setdefault("DEMO_PASSWORD", "test")

import tenancy
import database as db
import assistant_routes
import webapp


class LabSeriesIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._stack = ExitStack()
        self._saved_db_path = tenancy.DB_PATH
        self._saved_fernet = tenancy.FERNET_KEY
        self._saved_env_db_path = os.environ.get("DB_PATH")
        self.dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.dir.name) / "lab-series-integration.sqlite3"
        key = Fernet.generate_key().decode()
        tenancy.FERNET_KEY = key
        os.environ["DB_PATH"] = str(self.db_path)
        tenancy.DB_PATH = self.db_path
        tenancy.init()
        db.init()
        self.family = tenancy.create_family("Lab family", 1001)
        db.add_patient(self.family, "Саша", birth_date="2020-01-01")
        self.client = TestClient(webapp.app, base_url="https://archive.example")
        self._stack.enter_context(patch.object(tenancy, "families_for_user", lambda u: [{"id": self.family}]))
        self._stack.enter_context(patch.object(tenancy, "role_for_user", lambda f, u: "owner"))
        self._stack.enter_context(patch.object(tenancy, "get_family", lambda f: {"id": int(f)}))
        self._stack.enter_context(patch.object(webapp, "is_demo_user", lambda u: False))
        if webapp.current_user not in webapp.app.dependency_overrides:
            self._added_override = True
            webapp.app.dependency_overrides[webapp.current_user] = lambda: 1001
        else:
            self._added_override = False
        self._digest = 0

    def tearDown(self):
        self._stack.close()
        tenancy.DB_PATH = self._saved_db_path
        tenancy.FERNET_KEY = self._saved_fernet
        if self._saved_env_db_path is None:
            os.environ.pop("DB_PATH", None)
        else:
            os.environ["DB_PATH"] = self._saved_env_db_path
        if self._added_override:
            webapp.app.dependency_overrides.pop(webapp.current_user, None)
        self.dir.cleanup()

    def _add_doc(self, name, doc_date, lab_results):
        self._digest += 1
        db.add_doc(self.family, "Саша", name, "лабораторный отчёт", doc_date,
                   "local://t", "local://ocr", "текст", ["тест"], f"lab-series-{self._digest}",
                   analysis={"lab_results": lab_results})

    def _get_series(self, **params):
        url = f"/api/lab-series?family_id={self.family}&patient=Саша"
        for k, v in params.items():
            url += f"&{k}={v}"
        return self.client.get(url)

    def test_real_encrypted_rows_produce_merged_converted_series(self):
        self._add_doc("ОАК", "2026-04-10", [
            {"name": "Гемоглобин", "value": "115", "unit": "г/л", "page": 1, "source": "Гемоглобин 115 г/л"},
            {"name": "hb", "value": "120", "unit": "g/L", "page": 1},
            {"name": "Гемоглобин", "value": "1.2", "unit": "g/dL", "page": 1},
            {"name": "Глюкоза", "value": "5.5", "unit": "mmol/L"},
            {"name": "Глюкоза", "value": "100", "unit": "mg/dL"},
        ])
        self._add_doc("ОАК копия", "2026-04-10", [
            {"name": "Гемоглобин", "value": "115", "unit": "г/л", "page": 1, "source": "Гемоглобин 115 г/л (копия)"},
        ])
        response = self._get_series()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["family_id"], self.family)
        groups = {g["analyte"]: g for g in body["analytes"]}
        hemoglobin = groups["hemoglobin"]
        self.assertEqual(hemoglobin["unit"], "g/L")
        self.assertEqual(hemoglobin["registry"], True)
        self.assertEqual(len(hemoglobin["series"]), 4)
        self.assertEqual({e["numeric"] for e in hemoglobin["series"]}, {115.0, 120.0, 12.0})
        self.assertTrue(any(e["duplicate"] for e in hemoglobin["series"]))
        glucose_units = {g["unit"] for g in body["analytes"] if g["analyte"] == "glucose"}
        self.assertIn("mmol/L", glucose_units)
        self.assertIn("mg/dL", glucose_units)  # unknown unit kept separate, not converted/merged

    def test_analyte_and_unit_filters_work_against_real_rows(self):
        self._add_doc("ОАК", "2026-04-10", [
            {"name": "Гемоглобин", "value": "115", "unit": "г/л"},
            {"name": "Глюкоза", "value": "5.5", "unit": "mmol/L"},
        ])
        response = self._get_series(analyte="hb", unit="g/L")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual({g["analyte"] for g in response.json()["analytes"]}, {"hemoglobin"})

    def test_cross_family_isolation_at_data_layer(self):
        other = tenancy.create_family("Foreign family", 1002)
        db.add_patient(other, "Саша")
        self._add_doc("Секрет", "2026-04-10", [
            {"name": "Гемоглобин", "value": "999", "unit": "г/л"},
        ])
        with patch.object(tenancy, "families_for_user", lambda u: [{"id": self.family}]):
            response = self.client.get(f"/api/lab-series?family_id={other}&patient=Саша")
        self.assertEqual(response.status_code, 403, response.text)

    def test_duplicate_entries_are_retained_not_dropped(self):
        self._add_doc("ОАК", "2026-04-10", [
            {"name": "Гемоглобин", "value": "115", "unit": "г/л"},
            {"name": "Гемоглобин", "value": "115", "unit": "г/л", "source": "повтор строки"},
        ])
        groups = {g["analyte"]: g for g in self._get_series().json()["analytes"]}
        entries = groups["hemoglobin"]["series"]
        self.assertEqual(len(entries), 2)
        self.assertEqual(sum(1 for e in entries if e["duplicate"]), 1)
        self.assertTrue(all(e["date"] == "2026-04-10" for e in entries))


if __name__ == "__main__":
    unittest.main()
