import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ai_trace_log
from ai_trace_log import TraceProtectionError


def _read_log(path):
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _rows(path):
    return [json.loads(line) for line in _read_log(path).splitlines() if line.strip()]


def _reset_key():
    ai_trace_log.reset_trace_key()


class AITraceLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.trace_path = Path(self.tmp.name) / "ai_trace.log"
        self.protected_path = Path(self.tmp.name) / "ai_trace_protected.jsonl"
        self.addCleanup(self.tmp.cleanup)
        logger = ai_trace_log.logging.getLogger("medical_ai_trace")
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        ai_trace_log._handler = None
        _reset_key()

    def _env(self, **overrides):
        env = {
            "AI_TRACE_FULL_CONTENT_ENABLED": "false",
            "AI_TRACE_PROTECTION_KEY": "",
            "AI_TRACE_PROTECTION_KEY_FILE": "",
            "DEID_SECRET_DIR": "",
            "DEID_PSEUDONYM_KEY": "",
            "DEID_PSEUDONYM_KEY_FILE": "",
            "AI_TRACE_LOG_PATH": str(self.trace_path),
            "AI_TRACE_PROTECTED_PATH": str(self.protected_path),
        }
        env.update(overrides)
        return env

    def test_emit_full_never_writes_plaintext_even_when_legacy_flag_true(self):
        key = "0123456789abcdef0123456789abcdef"  # 32 bytes
        env = self._env(
            AI_TRACE_FULL_CONTENT_ENABLED="true",
            AI_TRACE_PROTECTION_KEY=key,
        )
        with patch.dict("os.environ", env, clear=True):
            _reset_key()
            trace_id = ai_trace_log.start(family_id=7, actor_id=9, mode="analysis", query="секретный медицинский вопрос")
            envelope = ai_trace_log.emit_full(trace_id, "request.raw", query="секретный медицинский вопрос",
                                              context="фрагмент OCR с Ивановым", api_key="pza_SuperSecret123")
            self.assertIsInstance(envelope, dict)
            self.assertEqual(envelope["trace_id"], trace_id)
            self.assertEqual(envelope["stage"], "request.raw")
            self.assertEqual(envelope["v"], 1)

        ordinary_bytes = self.trace_path.read_bytes()
        protected_bytes = self.protected_path.read_bytes() if self.protected_path.exists() else b""
        for blob in (ordinary_bytes, protected_bytes):
            self.assertNotIn("секретный медицинский вопрос".encode("utf-8"), blob)
            self.assertNotIn("фрагмент OCR с Ивановым".encode("utf-8"), blob)
            self.assertNotIn(b"pza_SuperSecret123", blob)
        protected_rows = _rows(self.protected_path)
        self.assertEqual(len(protected_rows), 1)
        row = protected_rows[0]
        self.assertEqual(row["trace_id"], trace_id)
        self.assertEqual(row["stage"], "request.raw")
        for field in ("nonce", "ct", "tag", "v"):
            self.assertIn(field, row)
        ordinary_stages = {r["stage"] for r in _rows(self.trace_path)}
        self.assertIn("request.start", ordinary_stages)
        self.assertIn("request.raw.protected", ordinary_stages)
        self.assertNotIn("request.raw", ordinary_stages)
        self.assertNotIn("секретный", _read_log(self.trace_path))

    def test_emit_protected_does_not_truncate_large_model_payload_fields(self):
        trace_id = "largepayload1234567890123456789012"
        long_response = "А" * 120000
        key = b"0123456789abcdef0123456789abcdef"
        with patch.dict(os.environ, self._env(AI_TRACE_PROTECTION_KEY=key.decode("ascii"))):
            ai_trace_log.emit_protected(trace_id, "model.raw_response", raw_response=long_response)
            records = ai_trace_log.read_protected_trace_records(trace_id, path=str(self.protected_path), key=key)
        self.assertEqual(records[0]["raw_response"], long_response)
        self.assertEqual(len(records[0]["raw_response"]), 120000)

    def test_emit_protected_preserves_single_pass_sanitized_payload(self):
        key = "fedcba9876543210fedcba9876543210"
        env = self._env(AI_TRACE_PROTECTION_KEY=key)
        with patch.dict("os.environ", env, clear=True):
            _reset_key()
            trace_id = ai_trace_log.start(family_id=1, actor_id=2, mode="archive", query="приватный вопрос")
            ai_trace_log.emit_protected(trace_id, "general_medical.model_request",
                                        sanitized_messages=[{"role": "user", "content": "Пациент: [PATIENT_42]"}],
                                        deid_summary={"total": 1, "categories": {"PATIENT": 1}},
                                        redaction_total=1, provider="polza", model="test-model")
            ai_trace_log.emit_protected(trace_id, "general_medical.model_raw_response",
                                        raw_response="Ответ модели про [PATIENT_42]",
                                        processed_response="Ответ модели про [PATIENT_42]",
                                        provider="polza", model="test-model", finish_reason="stop",
                                        prompt_tokens=5, completion_tokens=3, total_tokens=8,
                                        requested_max_tokens=1200, duration_ms=42, attempts=1)
            ai_trace_log.emit(trace_id, "general_medical.model_completion_metadata",
                              provider="polza", model="test-model", finish_reason="stop",
                              prompt_tokens=5, completion_tokens=3, total_tokens=8,
                              requested_max_tokens=1200, duration_ms=42, attempts=1)
        self.assertTrue(self.protected_path.exists())
        protected_bytes = self.protected_path.read_bytes()
        self.assertNotIn("приватный вопрос".encode("utf-8"), protected_bytes)
        self.assertNotIn("Ответ модели".encode("utf-8"), protected_bytes)
        records = ai_trace_log.read_protected_trace_records(trace_id, path=str(self.protected_path),
                                                            key=key.encode("ascii"))
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["stage"], "general_medical.model_request")
        self.assertEqual(records[0]["sanitized_messages"], [{"role": "user", "content": "Пациент: [PATIENT_42]"}])
        self.assertEqual(records[0]["deid_summary"], {"total": 1, "categories": {"PATIENT": 1}})
        self.assertEqual(records[1]["stage"], "general_medical.model_raw_response")
        self.assertEqual(records[1]["raw_response"], "Ответ модели про [PATIENT_42]")
        self.assertEqual(records[1]["prompt_tokens"], 5)
        self.assertEqual(records[1]["duration_ms"], 42)
        ordinary_stages = {r["stage"] for r in _rows(self.trace_path)}
        self.assertIn("general_medical.model_request.protected", ordinary_stages)
        self.assertIn("general_medical.model_raw_response.protected", ordinary_stages)
        self.assertIn("general_medical.model_completion_metadata", ordinary_stages)
        self.assertNotIn("Пациент", _read_log(self.trace_path))

    def test_authorized_decrypt_readback_and_tamper_detection(self):
        key = b"0123456789abcdef0123456789abcdef"
        env = self._env(AI_TRACE_PROTECTION_KEY=key.decode("ascii"))
        with patch.dict("os.environ", env, clear=True):
            _reset_key()
            trace_id = ai_trace_log.start(family_id=3, actor_id=4, mode="analysis", query="q")
            ai_trace_log.emit_protected(trace_id, "model.raw_response", raw_response="Ответ модели", finish_reason="stop")
        with self.assertRaises(TraceProtectionError):
            ai_trace_log.read_protected_trace_records(trace_id, path=str(self.protected_path), key=b"x" * 32)
        records = ai_trace_log.read_protected_trace_records(trace_id, path=str(self.protected_path), key=key)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["raw_response"], "Ответ модели")

    def test_aad_tamper_fails_closed(self):
        """Tampering with AAD-bound envelope fields (trace_id/stage/ts/v) must fail decryption."""
        key = b"0123456789abcdef0123456789abcdef"
        env = self._env(AI_TRACE_PROTECTION_KEY=key.decode("ascii"))
        with patch.dict("os.environ", env, clear=True):
            _reset_key()
            trace_id = ai_trace_log.start(family_id=30, actor_id=31, mode="analysis", query="q")
            ai_trace_log.emit_protected(trace_id, "model.raw_response", raw_response="Ответ модели", finish_reason="stop")
        rows = _rows(self.protected_path)
        self.assertEqual(len(rows), 1)
        envelope = rows[0]

        # Tamper with the AAD-bound stage field in the envelope.
        tampered = dict(envelope)
        tampered["stage"] = "model.tampered_stage"
        with self.assertRaises(TraceProtectionError):
            ai_trace_log.decrypt_protected_trace(trace_id, tampered, key=key)

        # Tamper with the AAD-bound trace_id field in the envelope.
        tampered = dict(envelope)
        tampered["trace_id"] = "deadbeefdeadbeefdeadbeefdeadbeef"
        with self.assertRaises(TraceProtectionError):
            ai_trace_log.decrypt_protected_trace(trace_id, tampered, key=key)

        # Tamper with the AAD-bound version field.
        tampered = dict(envelope)
        tampered["v"] = 99
        with self.assertRaises(TraceProtectionError):
            ai_trace_log.decrypt_protected_trace(trace_id, tampered, key=key)

        # Tamper with the ciphertext itself.
        tampered = dict(envelope)
        ct_bytes = base64.b64decode(tampered["ct"])
        tampered["ct"] = base64.b64encode(bytes(a ^ 0xFF for a in ct_bytes)).decode("ascii")
        with self.assertRaises(TraceProtectionError):
            ai_trace_log.decrypt_protected_trace(trace_id, tampered, key=key)

    def test_decrypt_rejects_trace_id_mismatch(self):
        """A valid envelope must not decrypt when the caller supplies a different trace_id."""
        key = b"0123456789abcdef0123456789abcdef"
        env = self._env(AI_TRACE_PROTECTION_KEY=key.decode("ascii"))
        with patch.dict("os.environ", env, clear=True):
            _reset_key()
            trace_id = ai_trace_log.start(family_id=60, actor_id=61, mode="analysis", query="q")
            ai_trace_log.emit_protected(trace_id, "model.raw_response", raw_response="Ответ модели")
        rows = _rows(self.protected_path)
        self.assertEqual(len(rows), 1)
        envelope = rows[0]
        self.assertEqual(envelope["trace_id"], trace_id)

        # The correct trace_id decrypts the untampered envelope.
        record = ai_trace_log.decrypt_protected_trace(trace_id, envelope, key=key)
        self.assertEqual(record["raw_response"], "Ответ модели")

        # A different caller-supplied trace_id must fail closed (never silently match).
        with self.assertRaises(TraceProtectionError):
            ai_trace_log.decrypt_protected_trace("deadbeefdeadbeefdeadbeefdeadbeef", envelope, key=key)

        # An empty expected trace_id must also fail closed against a real envelope.
        with self.assertRaises(TraceProtectionError):
            ai_trace_log.decrypt_protected_trace("", envelope, key=key)

    def test_read_protected_trace_records_binds_requested_trace_id(self):
        """read_protected_trace_records returns only records for the requested trace_id."""
        key = b"0123456789abcdef0123456789abcdef"
        env = self._env(AI_TRACE_PROTECTION_KEY=key.decode("ascii"))
        with patch.dict("os.environ", env, clear=True):
            _reset_key()
            trace_id_a = ai_trace_log.start(family_id=70, actor_id=71, mode="analysis", query="qa")
            ai_trace_log.emit_protected(trace_id_a, "model.raw_response", raw_response="ответ A")
            trace_id_b = ai_trace_log.start(family_id=72, actor_id=73, mode="analysis", query="qb")
            ai_trace_log.emit_protected(trace_id_b, "model.raw_response", raw_response="ответ B")
        rows = _rows(self.protected_path)
        self.assertEqual(len(rows), 2)

        records_a = ai_trace_log.read_protected_trace_records(trace_id_a, path=str(self.protected_path), key=key)
        self.assertEqual(len(records_a), 1)
        self.assertEqual(records_a[0]["raw_response"], "ответ A")

        records_b = ai_trace_log.read_protected_trace_records(trace_id_b, path=str(self.protected_path), key=key)
        self.assertEqual(len(records_b), 1)
        self.assertEqual(records_b[0]["raw_response"], "ответ B")

        # A requested trace_id with no matching envelope yields an empty list (filter),
        # never another trace's records.
        records_none = ai_trace_log.read_protected_trace_records(
            "deadbeefdeadbeefdeadbeefdeadbeef", path=str(self.protected_path), key=key
        )
        self.assertEqual(records_none, [])

        # The read path binds the caller-requested trace_id: an envelope whose stored
        # trace_id differs from the requested one must fail closed even if the stored
        # field is rewritten to the requested id (AAD was bound to the original).
        envelope_for_b = next(r for r in rows if r["trace_id"] == trace_id_b)
        tampered = dict(envelope_for_b)
        tampered["trace_id"] = trace_id_a
        with self.assertRaises(TraceProtectionError):
            ai_trace_log.decrypt_protected_trace(trace_id_a, tampered, key=key)

    def test_read_protected_trace_records_trace_id_tamper_fails_closed(self):
        """Tampering only the persisted envelope trace_id must fail closed through read_protected_trace_records."""
        key = b"0123456789abcdef0123456789abcdef"
        env = self._env(AI_TRACE_PROTECTION_KEY=key.decode("ascii"))
        with patch.dict("os.environ", env, clear=True):
            _reset_key()
            trace_id = ai_trace_log.start(family_id=110, actor_id=111, mode="analysis", query="q")
            ai_trace_log.emit_protected(trace_id, "model.raw_response", raw_response="секретный ответ")
        rows = _rows(self.protected_path)
        self.assertEqual(len(rows), 1)
        envelope = rows[0]
        self.assertEqual(envelope["trace_id"], trace_id)

        # Normal filtering: an unrelated trace_id with no matching envelope yields [].
        records_none = ai_trace_log.read_protected_trace_records(
            "cafebabecafebabecafebabecafebabe", path=str(self.protected_path), key=key
        )
        self.assertEqual(records_none, [])

        # Tamper only the persisted envelope trace_id; ciphertext and AAD unchanged.
        requested_trace_id = "deadbeefdeadbeefdeadbeefdeadbeef"
        tampered = dict(envelope)
        tampered["trace_id"] = requested_trace_id
        self.protected_path.write_text(
            json.dumps(tampered, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8"
        )

        # The tampered envelope now passes the plaintext trace_id filter, but the AAD
        # was bound to the original trace_id: readback must fail closed with no plaintext.
        with self.assertRaises(TraceProtectionError) as cm:
            ai_trace_log.read_protected_trace_records(requested_trace_id, path=str(self.protected_path), key=key)
        self.assertNotIn("секретный ответ", str(cm.exception))

    def test_invalid_key_length_fails_closed(self):
        """Keys of invalid AES-GCM length must fail closed on write and read."""
        bad_key = b"short"
        env = self._env(AI_TRACE_PROTECTION_KEY=bad_key.decode("ascii"))
        with patch.dict("os.environ", env, clear=True):
            _reset_key()
            trace_id = ai_trace_log.start(family_id=40, actor_id=41, mode="analysis", query="q")
            with self.assertRaises(TraceProtectionError):
                ai_trace_log.emit_protected(trace_id, "model.raw_response", raw_response="Ответ модели")

        # Also fail on read path with a wrong-length key.
        good_key = b"0123456789abcdef0123456789abcdef"
        env2 = self._env(AI_TRACE_PROTECTION_KEY=good_key.decode("ascii"))
        with patch.dict("os.environ", env2, clear=True):
            _reset_key()
            trace_id2 = ai_trace_log.start(family_id=42, actor_id=43, mode="analysis", query="q")
            ai_trace_log.emit_protected(trace_id2, "model.raw_response", raw_response="Ответ модели 2")
        rows = _rows(self.protected_path)
        with self.assertRaises(TraceProtectionError):
            ai_trace_log.decrypt_protected_trace(trace_id2, rows[-1], key=b"short")

    def test_missing_key_fails_closed_with_metadata_only_marker(self):
        notdir = Path(self.tmp.name) / "not_a_directory"
        notdir.write_text("file")
        env = self._env(DEID_SECRET_DIR=str(notdir))
        with patch.dict("os.environ", env, clear=True):
            _reset_key()
            trace_id = ai_trace_log.start(family_id=5, actor_id=6, mode="analysis", query="private query")
            with self.assertRaises(TraceProtectionError):
                ai_trace_log.emit_full(trace_id, "request.raw", query="private query", context="secret context")
        ordinary = _read_log(self.trace_path)
        self.assertNotIn("private query", ordinary)
        self.assertNotIn("secret context", ordinary)
        rows = _rows(self.trace_path)
        self.assertTrue(any(r["trace_id"] == trace_id and "content_protection_failed" in r["stage"] for r in rows))
        self.assertFalse(self.protected_path.exists(),
                         "no protected record should be written when encryption cannot be performed")

    def test_unwritable_protected_path_fails_closed(self):
        key = "0123456789abcdef0123456789abcdef"
        unwritable_parent = Path(self.tmp.name) / "parent_0755"
        unwritable_parent.mkdir()
        unwritable_parent.chmod(0o755)
        protected = unwritable_parent / "ai_trace_protected.jsonl"
        env = self._env(AI_TRACE_PROTECTION_KEY=key, AI_TRACE_PROTECTED_PATH=str(protected))
        with patch.dict("os.environ", env, clear=True):
            _reset_key()
            trace_id = ai_trace_log.start(family_id=8, actor_id=9, mode="archive", query="q2")
            with self.assertRaises(TraceProtectionError):
                ai_trace_log.emit_full(trace_id, "model.request", query="q2")
        self.assertNotIn("q2", _read_log(self.trace_path))
        rows = _rows(self.trace_path)
        self.assertTrue(any(r.get("content_protection_failed") is True for r in rows))

    def test_emit_metadata_only_drops_content_fields(self):
        with patch.dict("os.environ", self._env(), clear=False):
            _reset_key()
            trace_id = ai_trace_log.start(family_id=10, actor_id=11, mode="archive", query="текст вопроса пациента")
            ai_trace_log.emit(trace_id, "archive.model_completion_metadata",
                              query="текст вопроса пациента", answer="полный ответ ИИ с диагнозом",
                              provider="polza", model="test-model", query_fp="a1b2c3d4e5f6",
                              prompt_tokens=3, total_tokens=7, finish_reason="stop")
        raw = _read_log(self.trace_path)
        self.assertNotIn("текст вопроса пациента", raw)
        self.assertNotIn("полный ответ ИИ с диагнозом", raw)
        rows = _rows(self.trace_path)
        meta = next(r for r in rows if r["stage"] == "archive.model_completion_metadata")
        self.assertEqual(meta["provider"], "polza")
        self.assertEqual(meta["model"], "test-model")
        self.assertEqual(meta["prompt_tokens"], 3)
        self.assertEqual(meta["total_tokens"], 7)
        self.assertEqual(meta["finish_reason"], "stop")
        self.assertNotIn("query", meta)
        self.assertNotIn("answer", meta)
        self.assertEqual(meta.get("query_fp"), "a1b2c3d4e5f6")

    def test_correlation_between_protected_and_ordinary_log(self):
        key = "0123456789abcdef0123456789abcdef"
        env = self._env(AI_TRACE_PROTECTION_KEY=key)
        with patch.dict("os.environ", env, clear=True):
            _reset_key()
            trace_id = ai_trace_log.start(family_id=12, actor_id=13, mode="analysis", query="q")
            ai_trace_log.emit_full(trace_id, "document.model_request", foo="bar")
            ai_trace_log.emit(trace_id, "document.model_completion_metadata", provider="polza")
        ordinary_ids = {r["trace_id"] for r in _rows(self.trace_path)}
        protected_rows = _rows(self.protected_path)
        self.assertIn(trace_id, ordinary_ids)
        self.assertEqual(protected_rows[0]["trace_id"], trace_id)
        ordinary_stages = {r["stage"] for r in _rows(self.trace_path)}
        self.assertIn("document.model_request.protected", ordinary_stages)
        self.assertIn("document.model_completion_metadata", ordinary_stages)

    def test_legacy_flag_values_never_enable_plaintext(self):
        key = "0123456789abcdef0123456789abcdef"
        for flag in ("true", "false", "1", "yes"):
            self.setUp()
            env = self._env(AI_TRACE_FULL_CONTENT_ENABLED=flag, AI_TRACE_PROTECTION_KEY=key)
            with patch.dict("os.environ", env, clear=True):
                _reset_key()
                trace_id = ai_trace_log.start(family_id=20, actor_id=21, mode="analysis", query="полный текст")
                ai_trace_log.emit_full(trace_id, "request.raw", query="полный текст", raw_response="сырой ответ")
            blob = self.trace_path.read_bytes() + (self.protected_path.read_bytes() if self.protected_path.exists() else b"")
            self.assertNotIn("полный текст".encode("utf-8"), blob)
            self.assertNotIn("сырой ответ".encode("utf-8"), blob)


if __name__ == "__main__":
    unittest.main()
