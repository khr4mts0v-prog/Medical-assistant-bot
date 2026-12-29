"""Stage 0: the legacy consent module is inert.

Account-level AI consent has been removed as a product concept. The module is kept
only as an import-compatible shim; it performs no gating and no persistence. Every
test fixture is synthetic.
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ai_consent
import tenancy


class InertAIConsentTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "consent.sqlite3"
        self.db_path_patch = patch.object(tenancy, "DB_PATH", self.db_path)
        self.db_path_patch.start()

    def tearDown(self):
        self.db_path_patch.stop()
        self.temp_dir.cleanup()

    def test_get_always_reports_granted_without_any_table(self):
        # No ai_external_consent table is created; inert module never gates.
        for uid in (101, 202, 999):
            state = ai_consent.get(uid)
            self.assertTrue(state["granted"])
            self.assertEqual(state["version"], ai_consent.CONSENT_VERSION)

    def test_set_consent_is_a_noop_and_never_writes(self):
        with patch("tenancy.connect") as connect:
            state = ai_consent.set_consent(101, True)
            connect.assert_not_called()
        self.assertTrue(state["granted"])
        state = ai_consent.set_consent(101, False)
        self.assertTrue(state["granted"])  # inert: always reports granted

    def test_non_boolean_is_accepted_but_inert(self):
        # Legacy strict validation is intentionally not preserved: consent is
        # not a runtime concept anymore.
        for value in ("true", 1, None, "yes"):
            self.assertTrue(ai_consent.set_consent(101, value)["granted"])


if __name__ == "__main__":
    unittest.main()