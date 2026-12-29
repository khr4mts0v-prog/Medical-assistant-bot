import os
import tempfile
import unittest
from pathlib import Path
from cryptography.fernet import Fernet

# This module's own isolated temporary database. Stored in a module constant
# so that setUp can always recover it even when another test module running in
# the same pytest process has mutated tenancy.DB_PATH / os.environ["DB_PATH"]
# at import time (database.init() runs at import time and tenancy.DB_PATH is
# bound at module import, so the path must be re-asserted per test).
TMP = tempfile.TemporaryDirectory()
THIS_DB_PATH = Path(TMP.name) / "test.sqlite3"
os.environ["DB_PATH"] = str(THIS_DB_PATH)
ISOLATED_FERNET_KEY = Fernet.generate_key().decode()
os.environ["FERNET_KEY"] = ISOLATED_FERNET_KEY

import tenancy
# Other test modules may import tenancy before this module sets its isolated key.
tenancy.DB_PATH = THIS_DB_PATH
tenancy.FERNET_KEY = os.environ["FERNET_KEY"]
import database
# Force schema creation onto this module's own DB regardless of import order.
database.init()


def _reset_isolated_state():
    """Restore this module's isolated DB/key/module state deterministically."""
    os.environ["DB_PATH"] = str(THIS_DB_PATH)
    os.environ["FERNET_KEY"] = ISOLATED_FERNET_KEY
    tenancy.DB_PATH = THIS_DB_PATH
    tenancy.FERNET_KEY = ISOLATED_FERNET_KEY
    database.init()


class TenantIsolationTests(unittest.TestCase):
    def setUp(self):
        _reset_isolated_state()
        tenancy.init()
        self.a = tenancy.create_family("Family A", 101)
        self.b = tenancy.create_family("Family B", 202)
        database.add_patient(self.a, "Patient A")
        database.add_patient(self.b, "Patient B")

    def test_patient_lists_are_scoped(self):
        self.assertEqual(database.patients(self.a), ["Patient A"])
        self.assertEqual(database.patients(self.b), ["Patient B"])

    def test_patient_aliases_are_encrypted_and_family_scoped(self):
        database.add_patient(self.a, "Олег", aliases=[
            "Иванов Иван Петрович", "Иванов И.П.", "Иванов И."
        ])
        record = next(row for row in database.patient_records(self.a) if row["name"] == "Олег")
        self.assertEqual(record["aliases"], ["Олег", "Иванов Иван Петрович", "Иванов И.П.", "Иванов И."])
        self.assertTrue(record["aliases_configured"])
        self.assertNotIn("Олег", [row["name"] for row in database.patient_records(self.b)])
        with tenancy.connect() as conn:
            stored = conn.execute(
                "SELECT aliases_enc FROM patients WHERE family_id=? AND name='Олег'", (self.a,)
            ).fetchone()["aliases_enc"]
        self.assertNotIn(b"Ivanov", bytes(stored))
        self.assertNotIn("Иванов".encode("utf-8"), bytes(stored))

    def test_document_search_is_scoped_and_text_encrypted(self):
        database.add_doc(self.a, "Patient A", "a.pdf", "analysis", "01-01-2026",
                         "FamilyA/a.pdf", "FamilyA/a.txt", "secret alpha", ["alpha"], "digest-a")
        database.add_doc(self.b, "Patient B", "b.pdf", "analysis", "01-01-2026",
                         "FamilyB/b.pdf", "FamilyB/b.txt", "secret beta", ["beta"], "digest-b")
        self.assertEqual(len(database.search(self.a, "Patient A", "alpha")), 1)
        self.assertEqual(database.search(self.a, "Patient A", "beta"), [])
        self.assertEqual(database.context(self.a, "Patient A", "beta"), "")
        with tenancy.connect() as conn:
            stored=conn.execute("SELECT text FROM docs WHERE family_id=?",(self.a,)).fetchone()["text"]
        self.assertNotIn(b"secret alpha", bytes(stored))

    def test_membership_is_family_specific(self):
        self.assertEqual(tenancy.role_for_user(self.a, 101), "owner")
        self.assertIsNone(tenancy.role_for_user(self.b, 101))
        with self.assertRaises(PermissionError):
            tenancy.add_member(self.b, 303, actor_id=101)

    def test_token_is_encrypted_and_roundtrips(self):
        token = "secret-yandex-token"
        tenancy.save_yadisk_token(self.a, token, "test account")
        self.assertEqual(tenancy.get_yadisk_token(self.a), token)
        family = tenancy.get_family(self.a)
        self.assertNotIn(token.encode(), bytes(family["yadisk_token_enc"]))

    def test_isolation_survives_cross_module_db_path_leakage(self):
        # Regression: simulate another test module (e.g. test_patient_memory or
        # test_demo_tenant) running first in the same process and leaving
        # tenancy.DB_PATH / os.environ["DB_PATH"] pointing at a foreign DB with
        # its own data and key. The per-test reset must recover this module's
        # isolated DB so the assertions below hold on THIS_DB_PATH only.
        foreign = tempfile.TemporaryDirectory()
        try:
            foreign_path = Path(foreign.name) / "foreign.sqlite3"
            os.environ["DB_PATH"] = str(foreign_path)
            os.environ["FERNET_KEY"] = Fernet.generate_key().decode()
            tenancy.DB_PATH = foreign_path
            tenancy.FERNET_KEY = os.environ["FERNET_KEY"]
            tenancy.init()
            database.init()
            foreign_fid = tenancy.create_family("Foreign family", 99999)
            database.add_patient(foreign_fid, "Foreign patient")

            # Now run this module's isolation bootstrap exactly as setUp does.
            _reset_isolated_state()
            tenancy.init()
            a = tenancy.create_family("Family A", 101)
            b = tenancy.create_family("Family B", 202)
            database.add_patient(a, "Patient A")
            database.add_patient(b, "Patient B")

            self.assertEqual(database.patients(a), ["Patient A"])
            self.assertEqual(database.patients(b), ["Patient B"])
            # The foreign DB's data must not leak into this module's DB.
            self.assertNotIn("Foreign family", [f["name"] for f in tenancy.families_for_user(99999)])
            # Both module globals and environment are restored to the isolated values.
            self.assertEqual(tenancy.DB_PATH, THIS_DB_PATH)
            self.assertEqual(tenancy.FERNET_KEY, ISOLATED_FERNET_KEY)
            self.assertEqual(Path(os.environ["DB_PATH"]), THIS_DB_PATH)
            self.assertEqual(os.environ["FERNET_KEY"], ISOLATED_FERNET_KEY)
        finally:
            _reset_isolated_state()
            foreign.cleanup()


if __name__ == "__main__":
    unittest.main()
