"""Atomic legacy-schema migration tests for database.init().

All tests use disposable temporary SQLite databases. They verify that the
legacy single-family migration runs inside one explicit BEGIN IMMEDIATE
transaction so that any failure rolls back every DDL operation, leaving the
original schema and data intact.

Imports are deliberately deferred so this module does not become the first
importer of tenancy/database and thereby lock process-wide tenancy.DB_PATH to
a throwaway file for other test modules.
"""
import os
import pathlib
import sqlite3
import tempfile
import unittest

from cryptography.fernet import Fernet

_FERNET_KEY = Fernet.generate_key().decode()


def _tenancy():
    import tenancy
    tenancy.FERNET_KEY = _FERNET_KEY
    return tenancy


def _database():
    import database
    return database


def _fresh_path():
    return os.path.join(tempfile.mkdtemp(prefix="mig_"), "db.sqlite3")


def _use_db(path):
    t = _tenancy()
    t.DB_PATH = pathlib.Path(path)
    t.FERNET_KEY = _FERNET_KEY


def _tables(path):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    out = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    c.close()
    return out


def _columns(path, table):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    out = {r["name"] for r in c.execute("PRAGMA table_info(%s)" % table)}
    c.close()
    return out


def _rows(path, table, sql, params=()):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    out = c.execute(sql, params).fetchall()
    c.close()
    return out


def _write_legacy_db(path):
    """Create an old single-family schema with data (no family_id columns)."""
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE patients(id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE)")
    c.execute("CREATE TABLE docs(id INTEGER PRIMARY KEY, patient TEXT COLLATE NOCASE, "
              "name TEXT, kind TEXT, date TEXT, remote TEXT, ocr_remote TEXT, text TEXT, "
              "keywords TEXT, analysis TEXT, digest TEXT, added TEXT)")
    c.execute("INSERT INTO patients(name) VALUES('alice')")
    c.execute("INSERT INTO patients(name) VALUES('bob')")
    c.execute("INSERT INTO docs(patient,name) VALUES('alice','a.pdf')")
    c.execute("INSERT INTO docs(patient,name) VALUES('bob','b.pdf')")
    c.commit()
    c.close()


def _write_partial_new_schema_db(path):
    """Create a schema that already has family_id (so renames are skipped) but
    is missing the conditional columns birth_date/aliases/analysis."""
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE patients(id INTEGER PRIMARY KEY, family_id INTEGER NOT NULL, "
              "name TEXT NOT NULL COLLATE NOCASE, UNIQUE(family_id,name))")
    c.execute("CREATE TABLE docs(id INTEGER PRIMARY KEY, family_id INTEGER NOT NULL, "
              "patient TEXT NOT NULL COLLATE NOCASE, name TEXT, kind TEXT, date TEXT, "
              "remote TEXT, ocr_remote TEXT, text TEXT, keywords TEXT, digest TEXT, added TEXT, "
              "UNIQUE(family_id,patient,digest))")
    c.commit()
    c.close()


class _ConnProxy:
    """Thin proxy around a real connection that can deterministically fail one
    or more executed statements without altering application code."""

    def __init__(self, conn, deny_fn):
        self._conn = conn
        self._deny_fn = deny_fn

    def execute(self, sql, parameters=()):
        if self._deny_fn is not None and self._deny_fn(sql):
            raise sqlite3.OperationalError("injected deterministic migration failure")
        return self._conn.execute(sql, parameters)

    def close(self):
        return self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _patch_connect(deny_fn):
    tenancy = _tenancy()
    database = _database()
    original = tenancy.connect

    def patched():
        return _ConnProxy(original(), deny_fn)

    database.connect = patched


def _unpatch_connect():
    database = _database()
    tenancy = _tenancy()
    database.connect = tenancy.connect


def _run_init_with_deny(path, deny_fn):
    _use_db(path)
    _patch_connect(deny_fn)
    raised = False
    try:
        _database().init()
    except Exception:
        raised = True
    finally:
        _unpatch_connect()
    return "raised" if raised else "ok"


class DatabaseMigrationTests(unittest.TestCase):
    def setUp(self):
        self.path = _fresh_path()

    def test_legacy_migration_success_preserves_legacy_data(self):
        _write_legacy_db(self.path)
        _use_db(self.path)
        _database().init()

        tables = _tables(self.path)
        self.assertIn("legacy_patients", tables)
        self.assertIn("legacy_docs", tables)
        self.assertIn("patients", tables)
        self.assertIn("docs", tables)
        self.assertIn("pending_docs", tables)

        # New family-scoped tables exist with required columns.
        pcols = _columns(self.path, "patients")
        self.assertIn("family_id", pcols)
        self.assertIn("birth_date", pcols)
        self.assertIn("aliases_enc", pcols)
        self.assertIn("aliases_configured", pcols)
        dcols = _columns(self.path, "docs")
        self.assertIn("analysis", dcols)
        self.assertIn("family_id", dcols)

        # New tables start empty; legacy data preserved under legacy_*.
        self.assertEqual(_rows(self.path, "patients", "SELECT COUNT(*) n FROM patients")[0]["n"], 0)
        self.assertEqual(_rows(self.path, "docs", "SELECT COUNT(*) n FROM docs")[0]["n"], 0)
        self.assertEqual(sorted(r["name"] for r in _rows(self.path, "legacy_patients",
                                                         "SELECT name FROM legacy_patients")),
                         ["alice", "bob"])
        self.assertEqual(sorted(r["name"] for r in _rows(self.path, "legacy_docs",
                                                         "SELECT name FROM legacy_docs")),
                         ["a.pdf", "b.pdf"])

    def test_failure_during_second_rename_rolls_back(self):
        _write_legacy_db(self.path)
        deny = lambda sql: "RENAME TO LEGACY_DOCS" in sql.upper()
        result = _run_init_with_deny(self.path, deny)
        self.assertEqual(result, "raised")

        tables = _tables(self.path)
        # Original table names restored with their data; no partial migration.
        self.assertIn("patients", tables)
        self.assertIn("docs", tables)
        self.assertNotIn("legacy_patients", tables)
        self.assertNotIn("legacy_docs", tables)
        self.assertNotIn("pending_docs", tables)
        self.assertEqual(sorted(r["name"] for r in _rows(self.path, "patients",
                                                         "SELECT name FROM patients")),
                         ["alice", "bob"])
        self.assertEqual(sorted(r["name"] for r in _rows(self.path, "docs",
                                                         "SELECT name FROM docs")),
                         ["a.pdf", "b.pdf"])
        # New schema was not created.
        self.assertNotIn("family_id", _columns(self.path, "patients"))

    def test_failure_after_renames_during_schema_creation_rolls_back(self):
        _write_legacy_db(self.path)
        # Deny the new `patients` schema creation so both renames succeeded but
        # the new schema was not created; everything must still roll back.
        deny = lambda sql: sql.strip().upper().startswith("CREATE TABLE IF NOT EXISTS PATIENTS")
        result = _run_init_with_deny(self.path, deny)
        self.assertEqual(result, "raised")

        tables = _tables(self.path)
        self.assertIn("patients", tables)
        self.assertIn("docs", tables)
        self.assertNotIn("legacy_patients", tables)
        self.assertNotIn("legacy_docs", tables)
        self.assertNotIn("pending_docs", tables)
        self.assertEqual(sorted(r["name"] for r in _rows(self.path, "patients",
                                                         "SELECT name FROM patients")),
                         ["alice", "bob"])

    def test_rerun_on_already_migrated_schema_is_idempotent(self):
        _write_legacy_db(self.path)
        _use_db(self.path)
        _database().init()
        first_tables = _tables(self.path)

        # Rerun must not rename legacy_* again or duplicate schema.
        _database().init()
        second_tables = _tables(self.path)
        self.assertEqual(first_tables, second_tables)
        self.assertIn("legacy_patients", second_tables)
        self.assertIn("legacy_docs", second_tables)
        self.assertEqual(sorted(r["name"] for r in _rows(self.path, "legacy_patients",
                                                         "SELECT name FROM legacy_patients")),
                         ["alice", "bob"])
        # New patients table still empty (legacy data not assigned to a family).
        self.assertEqual(_rows(self.path, "patients", "SELECT COUNT(*) n FROM patients")[0]["n"], 0)

    def test_rerun_on_fresh_db_is_idempotent(self):
        _use_db(self.path)
        _database().init()
        tables_first = _tables(self.path)
        _database().init()
        self.assertEqual(_tables(self.path), tables_first)
        self.assertIn("patients", tables_first)
        self.assertIn("docs", tables_first)
        self.assertIn("pending_docs", tables_first)
        self.assertNotIn("legacy_patients", tables_first)

    def test_rerun_after_simulated_interrupted_migration_is_consistent(self):
        _write_legacy_db(self.path)
        deny = lambda sql: "RENAME TO LEGACY_DOCS" in sql.upper()
        self.assertEqual(_run_init_with_deny(self.path, deny), "raised")

        # Interrupted run left the schema consistent (original tables intact).
        tables_after_fail = _tables(self.path)
        self.assertIn("patients", tables_after_fail)
        self.assertIn("docs", tables_after_fail)
        self.assertNotIn("legacy_patients", tables_after_fail)
        self.assertNotIn("pending_docs", tables_after_fail)

        # Rerun without injection now completes the migration atomically.
        _use_db(self.path)
        _database().init()
        tables = _tables(self.path)
        self.assertIn("legacy_patients", tables)
        self.assertIn("legacy_docs", tables)
        self.assertIn("patients", tables)
        self.assertIn("docs", tables)
        self.assertIn("pending_docs", tables)
        self.assertEqual(sorted(r["name"] for r in _rows(self.path, "legacy_patients",
                                                         "SELECT name FROM legacy_patients")),
                         ["alice", "bob"])

    def test_conditional_missing_column_migrations_still_work(self):
        _write_partial_new_schema_db(self.path)
        _use_db(self.path)
        _database().init()

        pcols = _columns(self.path, "patients")
        self.assertIn("birth_date", pcols)
        self.assertIn("aliases_enc", pcols)
        self.assertIn("aliases_configured", pcols)
        dcols = _columns(self.path, "docs")
        self.assertIn("analysis", dcols)
        # Rerun remains idempotent (no duplicate columns / errors).
        _database().init()
        self.assertIn("birth_date", _columns(self.path, "patients"))
        self.assertIn("analysis", _columns(self.path, "docs"))

    def test_init_leaves_no_partial_schema_after_injected_failure(self):
        _write_legacy_db(self.path)
        deny = lambda sql: "RENAME TO LEGACY_DOCS" in sql.upper()
        self.assertEqual(_run_init_with_deny(self.path, deny), "raised")
        # If the transaction had not been atomic, legacy_patients would exist.
        self.assertNotIn("legacy_patients", _tables(self.path))
        self.assertNotIn("legacy_docs", _tables(self.path))
        self.assertIn("patients", _tables(self.path))
        self.assertIn("docs", _tables(self.path))


if __name__ == "__main__":
    unittest.main()
