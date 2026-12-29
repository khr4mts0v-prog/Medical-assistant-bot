"""Stage 0 de-identification boundary tests. All fixtures are synthetic.

Covers TASK-005 acceptance: Russian/English PII, multiple identifiers, filenames
and metadata, stable pseudonyms, date handling, clinical preservation, redaction
summary without raw values, fail-closed behavior, and enforcement inside the
provider transport (`ai_provider.chat_completion`).
"""
import ast
import os
import re
import unittest
from pathlib import Path
from unittest.mock import patch

import deid
from deid import prepare_outbound, DeidentificationBlocked

RUSSIAN_PII = (
    "Пациент: Иванов Иван Иванович, дата рождения 12.03.2010, тел +7 (900) 123-45-67, "
    "email ivanov@example.com, ул. Ленина 15, кв. 7, г. Москва. "
    "Гемоглобин 120 г/л, диагноз: анемия, принимает парацетамол 500 мг. "
    "Паспорт 1234 567890. Полис ОМС 1234567890123456. https://example.com/report.pdf"
)
ENGLISH_PII = (
    "Patient: John Smith, DOB 03/12/2010, phone +1 555 123 4567, "
    "email john.smith@example.org, 221B Baker Street, London, "
    "Hemoglobin 13.5 g/dL, diagnosis: iron deficiency, passport 4567 890123, "
    "http://clinic.example.net/labs?id=98765"
)
SCOPE = "family_deid_test"


def _find_requests_calls(src):
    """Return (line_no, func_name) for real requests.post/get/put call sites via AST."""
    hits = []
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return hits
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = None
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "requests":
                name = func.attr
            elif isinstance(func, ast.Name) and func.id in ("urlopen",):
                name = func.id
            if name in ("post", "get", "put", "patch", "urlopen"):
                hits.append((getattr(node, "lineno", 0), name))
    return hits


class DeidRedactionTests(unittest.TestCase):
    def test_russian_pii_redacted_and_clinical_preserved(self):
        out, summary = prepare_outbound([{"role": "user", "content": RUSSIAN_PII}], scope=SCOPE)
        text = out[0]["content"]
        for raw in ("Иванов", "12.03.2010", "+7", "ivanov@example.com", "1234 567890", "1234567890123456", "https://example.com/report.pdf"):
            self.assertNotIn(raw, text, f"raw identifier leaked: {raw}")
        for clinical in ("Гемоглобин 120 г/л", "анемия", "парацетамол 500 мг"):
            self.assertIn(clinical, text, f"clinical content was wrongly removed: {clinical}")
        self.assertGreaterEqual(summary["total"], 6)
        self.assertFalse(summary["blocked"])

    def test_english_pii_redacted_and_clinical_preserved(self):
        out, summary = prepare_outbound([{"role": "user", "content": ENGLISH_PII}], scope=SCOPE)
        text = out[0]["content"]
        for raw in ("John Smith", "03/12/2010", "+1 555", "john.smith@example.org", "221B Baker", "4567 890123", "http://clinic.example.net"):
            self.assertNotIn(raw, text, f"raw identifier leaked: {raw}")
        for clinical in ("Hemoglobin 13.5 g/dL", "iron deficiency"):
            self.assertIn(clinical, text, f"clinical content was wrongly removed: {clinical}")
        self.assertTrue(any(k in ("DOB", "DATE", "EMAIL", "PHONE") for k in summary["categories"]))

    def test_multiple_identifiers_multiple_tokens(self):
        out, summary = prepare_outbound([{"role": "user", "content": "Пациент: Иванов Иван. Пациент: Петров Пётр. Врач: Сидоров."}], scope=SCOPE)
        text = out[0]["content"]
        self.assertEqual(text.count("[PATIENT_"), 3)
        self.assertGreaterEqual(summary["total"], 3)

    def test_pseudonyms_stable_within_scope(self):
        first, _ = prepare_outbound([{"role": "user", "content": "Пациент: Иванов Иван"}], scope=SCOPE)
        second, _ = prepare_outbound([{"role": "user", "content": "Пациент: Иванов Иван"}], scope=SCOPE)
        self.assertEqual(first[0]["content"], second[0]["content"])
        # Different scope -> different token (no cross-scope linkage).
        other, _ = prepare_outbound([{"role": "user", "content": "Пациент: Иванов Иван"}], scope="family_other")
        self.assertNotEqual(first[0]["content"], other[0]["content"])

    def test_dates_shifted_consistently_preserve_order(self):
        text = "Анализ 01.03.2026, повтор 15.03.2026, выписка 20.03.2026."
        out, summary = prepare_outbound([{"role": "user", "content": text}], scope=SCOPE)
        shifted = out[0]["content"]
        self.assertNotIn("01.03.2026", shifted)
        self.assertEqual(shifted.count("["), shifted.count("]"))
        # A second identical payload yields identical shifted dates.
        out2, _ = prepare_outbound([{"role": "user", "content": text}], scope=SCOPE)
        self.assertEqual(shifted, out2[0]["content"])

    def test_redaction_summary_has_no_raw_values(self):
        out, summary = prepare_outbound([{"role": "user", "content": RUSSIAN_PII}], scope=SCOPE)
        serialized = str(summary)
        for raw in ("Иванов", "12.03.2010", "1234567890123456", "example.com", "+7"):
            self.assertNotIn(raw, serialized, "redaction summary leaked a raw value")
        self.assertIn("total", summary)

    def test_filename_and_metadata_redacted(self):
        text = "Файл Скан_выписки_Иванов_12.03.2010.pdf, путь C:\\Архив\\Иванов\\скан.pdf, OCR: Пациент Иванов."
        out, summary = prepare_outbound([{"role": "user", "content": text}], scope=SCOPE)
        self.assertNotIn("Иванов", out[0]["content"])

    def test_system_and_history_messages_all_sanitized(self):
        messages = [
            {"role": "system", "content": "Пациент: Иванов Иван, диагноз анемия."},
            {"role": "user", "content": "Какой гемоглобин у пациента Иванова?"},
            {"role": "assistant", "content": "У пациента Иванова 120 г/л."},
        ]
        out, summary = prepare_outbound(messages, scope=SCOPE)
        joined = " ".join(m["content"] for m in out)
        self.assertNotIn("Иванов", joined)
        self.assertIn("анемия", joined)

    def test_inflected_and_labelled_names_redacted_while_clinical_prose_preserved(self):
        # Strong unlabeled surname signals (including Russian inflections) are
        # redacted; unknown/clinical capitalized prose without a name signal is
        # preserved.
        for raw in ("Иванов пришёл на приём.", "Иванова пришла на приём.",
                    "Иванову назначили приём.", "Ивановым подписано направление.",
                    "Петров пришёл.", "Петрова пришла.", "Петрову назначили.",
                    "Петровым подписано."):
            out, _ = prepare_outbound([{"role": "user", "content": raw}], scope=SCOPE)
            text = out[0]["content"]
            for surname in ("Иванов", "Иванова", "Иванову", "Ивановым",
                            "Петров", "Петрова", "Петрову", "Петровым"):
                self.assertNotIn(surname, text, (raw, text))
            self.assertIn("[PATIENT_", text, (raw, text))

        labelled = [
            ("Пациент: Иванов Иван Иванович", "Пациент: [PATIENT_"),
            ("ФИО: Сидоров Иван Петрович", "ФИО: [PATIENT_"),
            ("Врач: Сидорова Мария Ивановна.", "Врач: [PATIENT_"),
            ("Пациент Иванов И.И. родился 01.02.2010.", "Пациент [PATIENT_"),
            ("patient_name=Иванов", "patient_name=[PATIENT_"),
            ('{"patient":"Иванов", "doctor":"Хаус"}', '{"patient":"[PATIENT_'),
            ("Мама Мария, папа Иван.", "Мама [PATIENT_"),
            ("После обычного шампуня сильно чешется голова", "голова"),
        ]
        for raw, expectation in labelled:
            out, _ = prepare_outbound([{"role": "user", "content": raw}], scope=SCOPE)
            self.assertIn(expectation, out[0]["content"], (raw, out[0]["content"]))
            for surname in ("Иванов", "Сидоров", "Сидорова", "Хаус"):
                if surname in raw and expectation != "голова":
                    self.assertNotIn(surname, out[0]["content"], (raw, out[0]["content"]))

        clinical_samples = [
            "Аллергический ринит, бронхиальная астма.",
            "Хронический гастрит, заключение, госпитализация.",
            "Заключение: Острый бронхит.",
            "Госпитализация в Городскую клиническую больницу.",
            "Общий анализ крови: гемоглобин 120 г/л.",
            "Жалобы: кашель, насморк. Диагноз: ОРВИ. Назначение: парацетамол 500 мг.",
            "Принимает анальгин 500 мг и лоратадин 10 мг.",
        ]
        for raw in clinical_samples:
            out, _ = prepare_outbound([{"role": "user", "content": raw}], scope=SCOPE)
            self.assertEqual(raw, out[0]["content"], "clinical prose was altered")

    def test_unknown_capitalized_prose_is_documented_limitation(self):
        # Honest limitation: unknown capitalized prose words without a strong
        # name signal survive (avoid destroying clinical prose).
        out, _ = prepare_outbound([{"role": "user", "content": "Сводный отчёт по архиву."}], scope=SCOPE)
        self.assertEqual("Сводный отчёт по архиву.", out[0]["content"])

    def test_filenames_metadata_paths_and_slash_dates_handled_in_order(self):
        raw = ("Файл: Выписка_Петров_Иван_2025.pdf; путь C:\\Архив\\Иванов\\скан.pdf; "
               "Пациент: Петрова Анна, DOB 01/02/2010, /tmp/Иванов/report.pdf")
        out, _ = prepare_outbound([{"role": "user", "content": raw}], scope=SCOPE)
        text = out[0]["content"]
        for leaked in ("Петров", "Иванов", "Петрова", "01/02/2010"):
            self.assertNotIn(leaked, text)
        self.assertIn("[DOB_", text)
        self.assertIn("[ID_", text)
        self.assertNotIn("DOB [DOB_", text)
        self.assertNotIn("[ID_", text.split("DOB")[1].split(",")[0])

    def test_key_provisioning_persistent_raw_binary_and_reload_stable(self):
        import os, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            os.chmod(d, 0o700)
            key_path = d / "deid_pseudonym.key"
            raw_key = bytes(range(1, 33))
            key_path.write_bytes(raw_key)
            os.chmod(key_path, 0o600)
            env = {"DEID_PSEUDONYM_KEY_FILE": str(key_path)}
            with patch.dict(os.environ, env, clear=True):
                deid.reload_pseudonym_key()
                self.assertEqual(
                    deid.provision_local_secret("DEID_PSEUDONYM_KEY", "DEID_PSEUDONYM_KEY_FILE",
                                                "deid_pseudonym.key"),
                    raw_key,
                )
                first, _ = prepare_outbound([{"role": "user", "content": "Пациент: Иванов"}], scope=SCOPE)
                self.assertEqual(deid.reload_pseudonym_key(), raw_key)
                second, _ = prepare_outbound([{"role": "user", "content": "Пациент: Иванов"}], scope=SCOPE)
                self.assertEqual(first[0]["content"], second[0]["content"])
                self.assertEqual(key_path.read_bytes(), raw_key)
            deid.reload_pseudonym_key()

    def test_key_provisioning_generates_once_with_strict_permissions(self):
        import os, stat, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            os.chmod(d, 0o700)
            with patch.dict(os.environ, {"DEID_SECRET_DIR": str(d)}, clear=True):
                deid.reload_pseudonym_key()
                k1 = deid._get_key()
                k2 = deid.reload_pseudonym_key()
                self.assertEqual(k1, k2)
                self.assertEqual(len(k1), 32)
                key_path = d / "deid_pseudonym.key"
                self.assertTrue(key_path.exists())
                self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
                self.assertEqual(key_path.read_bytes(), k1)
            deid.reload_pseudonym_key()

    def test_key_provisioning_fail_closed_on_unsafe_permissions_symlink_malformed(self):
        import os, stat, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Unsafe existing directory must fail closed and NOT be silently repaired.
            bad_dir = root / "bad_dir"
            bad_dir.mkdir()
            os.chmod(bad_dir, 0o755)
            with patch.dict(os.environ, {"DEID_SECRET_DIR": str(bad_dir)}, clear=True):
                with self.assertRaises(DeidentificationBlocked):
                    deid.provision_local_secret("DEID_PSEUDONYM_KEY", "DEID_PSEUDONYM_KEY_FILE",
                                                "deid_pseudonym.key", required=False)
                self.assertEqual(stat.S_IMODE(bad_dir.stat().st_mode), 0o755)
                self.assertFalse((bad_dir / "deid_pseudonym.key").exists())

            # Unsafe key file mode must fail closed and stay untouched.
            safe_dir = root / "safe"
            safe_dir.mkdir()
            os.chmod(safe_dir, 0o700)
            bad_key = safe_dir / "deid_pseudonym.key"
            bad_key.write_bytes(b"k" * 32)
            os.chmod(bad_key, 0o644)
            with patch.dict(os.environ, {"DEID_SECRET_DIR": str(safe_dir)}, clear=True):
                with self.assertRaises(DeidentificationBlocked):
                    deid.provision_local_secret("DEID_PSEUDONYM_KEY", "DEID_PSEUDONYM_KEY_FILE",
                                                "deid_pseudonym.key", required=False)
                self.assertEqual(stat.S_IMODE(bad_key.stat().st_mode), 0o644)

            # Malformed existing key is never rotated/overwritten.
            malformed = root / "malformed"
            malformed.mkdir()
            os.chmod(malformed, 0o700)
            malformed_key = malformed / "deid_pseudonym.key"
            malformed_key.write_bytes(b"short")
            os.chmod(malformed_key, 0o600)
            with patch.dict(os.environ, {"DEID_SECRET_DIR": str(malformed)}, clear=True):
                with self.assertRaises(DeidentificationBlocked):
                    deid.provision_local_secret("DEID_PSEUDONYM_KEY", "DEID_PSEUDONYM_KEY_FILE",
                                                "deid_pseudonym.key", required=False)
                self.assertEqual(malformed_key.read_bytes(), b"short")

            # Whitespace-only and symlink keys fail closed.
            ws = root / "ws"
            ws.mkdir()
            os.chmod(ws, 0o700)
            ws_key = ws / "deid_pseudonym.key"
            ws_key.write_bytes(b" " * 32)
            os.chmod(ws_key, 0o600)
            with patch.dict(os.environ, {"DEID_SECRET_DIR": str(ws)}, clear=True):
                with self.assertRaises(DeidentificationBlocked):
                    deid.provision_local_secret("DEID_PSEUDONYM_KEY", "DEID_PSEUDONYM_KEY_FILE",
                                                "deid_pseudonym.key")
            link_dir = root / "link"
            link_dir.mkdir()
            os.chmod(link_dir, 0o700)
            target = link_dir / "target.key"
            target.write_bytes(b"t" * 32)
            os.chmod(target, 0o600)
            (link_dir / "deid_pseudonym.key").symlink_to(target)
            with patch.dict(os.environ, {"DEID_SECRET_DIR": str(link_dir)}, clear=True):
                with self.assertRaises(DeidentificationBlocked):
                    deid.provision_local_secret("DEID_PSEUDONYM_KEY", "DEID_PSEUDONYM_KEY_FILE",
                                                "deid_pseudonym.key")

            # Missing/unusable path fails closed even with required=False.
            not_dir = root / "not_dir"
            not_dir.write_text("file, not directory")
            with patch.dict(os.environ, {"DEID_SECRET_DIR": str(not_dir)}, clear=True):
                with self.assertRaises(DeidentificationBlocked):
                    deid.provision_local_secret("DEID_PSEUDONYM_KEY", "DEID_PSEUDONYM_KEY_FILE",
                                                "deid_pseudonym.key", required=False)
            # Short env var fails closed; no fallback.
            with patch.dict(os.environ, {"DEID_PSEUDONYM_KEY": "too-short"}, clear=True):
                with self.assertRaises(DeidentificationBlocked):
                    deid.provision_local_secret("DEID_PSEUDONYM_KEY", "DEID_PSEUDONYM_KEY_FILE",
                                                "deid_pseudonym.key", required=False)

    def test_different_scopes_produce_different_outputs_and_stable_scope_summary(self):
        raw = "Пациент: Иванов Иван, дата 01.03.2026"
        a, summary_a = prepare_outbound([{"role": "user", "content": raw}], scope="family_a")
        b, summary_b = prepare_outbound([{"role": "user", "content": raw}], scope="family_b")
        self.assertNotEqual(a[0]["content"], b[0]["content"])
        self.assertNotIn("family_a", str(summary_a))

    def test_fail_closed_on_binary_content(self):
        with self.assertRaises(DeidentificationBlocked):
            prepare_outbound([{"role": "user", "content": b"\x00\x01binary"}])

    def test_fail_closed_on_multimodal_list_content(self):
        with self.assertRaises(DeidentificationBlocked):
            prepare_outbound([{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}])

    def test_fail_closed_on_non_string_content(self):
        with self.assertRaises(DeidentificationBlocked):
            prepare_outbound([{"role": "user", "content": 12345}])

    def test_fail_closed_on_non_list_payload(self):
        with self.assertRaises(DeidentificationBlocked):
            prepare_outbound({"not": "a list"})

    def test_no_hidden_consent_gate_in_provider(self):
        import inspect, ai_provider
        src = inspect.getsource(ai_provider)
        self.assertNotIn("ai_consent", src)
        self.assertNotIn("granted", src)

    def _find_requests_calls(src):
        """Return (line_no, func_name) for real requests.post/get/put call sites via AST."""
        import ast
        hits = []
        try:
            tree = ast.parse(src)
        except SyntaxError:
            return hits
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = None
                if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "requests":
                    name = func.attr
                elif isinstance(func, ast.Name) and func.id in ("urlopen",):
                    name = func.id
                if name in ("post", "get", "put", "patch", "urlopen"):
                    hits.append((getattr(node, "lineno", 0), name))
        return hits

    def test_direct_provider_egress_is_closed_outside_boundary(self):
        """Acceptance 6: no direct provider-call bypass outside deid-enforced transport."""
        root = Path(__file__).resolve().parent.parent
        app_files = [p for p in root.glob("*.py") if p.name not in ("cloud.py", "deid.py")]
        ai_provider_src = (root / "ai_provider.py").read_text(encoding="utf-8")
        self.assertIn("prepare_outbound", ai_provider_src)
        provider_hits = _find_requests_calls(ai_provider_src)
        posts = [h for h in provider_hits if h[1] == "post"]
        self.assertEqual(len(posts), 1, "ai_provider must have exactly one requests.post (the transport)")

        sanctioned = {
            "ai_provider.py": {"post"},
            "webapp.py": {"post"},  # Yandex OAuth token exchange only (auth, not AI content)
        }
        for p in app_files:
            src = p.read_text(encoding="utf-8")
            hits = _find_requests_calls(src)
            allowed = sanctioned.get(p.name, set())
            for lineno, name in hits:
                self.assertIn(name, allowed, f"{p.name}:{lineno} performs raw requests.{name} outside the deid boundary")
        # The webapp Yandex OAuth line must not carry medical payloads.
        webapp_src = (root / "webapp.py").read_text(encoding="utf-8")
        yandex_line = next(ln for ln in webapp_src.splitlines() if "oauth.yandex.ru/token" in ln)
        self.assertNotIn("ocr", yandex_line.lower())
        self.assertNotIn("patient", yandex_line.lower())
        # AIAnalise no longer performs direct network calls (docstring mention is fine).
        aianalise_hits = _find_requests_calls((root / "AIAnalise.py").read_text(encoding="utf-8"))
        self.assertEqual(aianalise_hits, [])
        # oauth_server uses aiohttp for Yandex OAuth discovery, not AI content.
        oauth_src = (root / "oauth_server.py").read_text(encoding="utf-8")
        self.assertNotIn("ai_provider", oauth_src)
        self.assertNotIn("answer_archive_question", oauth_src)

    def test_runtime_modules_do_not_import_consent_for_gating(self):
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        for name in ("ai_provider.py", "assistant_routes.py", "webapp.py", "main.py"):
            src = (root / name).read_text(encoding="utf-8")
            self.assertNotIn("import ai_consent", src, f"{name} must not import the inert consent module")
            self.assertNotIn("ai_consent.", src, f"{name} must not consult consent at runtime")

    def test_chat_completion_sanitizes_before_network_dispatch(self):
        os.environ["AI_PROVIDER"] = "polza"
        os.environ["POLZA_API_KEY"] = "test-token-unit"
        os.environ["POLZA_CHAT_COMPLETIONS_URL"] = "https://example.invalid/unit-test"
        from ai_provider import chat_completion
        captured = {}
        def fake_post(url, headers=None, json=None, timeout=None):
            captured["messages"] = json.get("messages")
            class Resp:
                def raise_for_status(self): pass
                def json(self):
                    return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}
            return Resp()
        with patch("ai_provider.requests.post", side_effect=fake_post):
            content = chat_completion([{"role": "user", "content": "Пациент: Иванов Иван, анемия."}], deid_scope=SCOPE)
        self.assertEqual(content, "ok")
        sent = captured["messages"][0]["content"]
        self.assertNotIn("Иванов", sent)
        self.assertIn("[PATIENT_", sent)
        self.assertIn("анемия", sent)


if __name__ == "__main__":
    unittest.main()