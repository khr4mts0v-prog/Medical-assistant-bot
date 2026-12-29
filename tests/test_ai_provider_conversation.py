import unittest
from unittest.mock import patch

import ai_provider
import deid
from AIAnalise import answer_question


class AIProviderConversationTests(unittest.TestCase):
    def test_nested_json_in_history_is_unwrapped(self):
        self.assertEqual(
            ai_provider._history_answer_text('{"answer":"{\\"answer\\":\\"Useful answer.\\"}"}'),
            "Useful answer.",
        )

    def test_structured_payload_without_answer_is_not_reused_as_history(self):
        self.assertEqual(ai_provider._history_answer_text('{"limitations":[],"data_completeness":"partial"}'), "")

    def test_history_answer_remains_bounded(self):
        self.assertEqual(len(ai_provider._history_answer_text("А" * 1500)), 1100)

    @patch("ai_provider.chat_completion", return_value="А" * 1500)
    def test_current_general_answer_is_not_truncated_to_history_limit(self, completion):
        answer = ai_provider.answer_archive_question(
            "Объясни подробнее", "не идентифицирован", history=[]
        )
        self.assertEqual(len(answer), 1500)
        self.assertEqual(answer, "А" * 1500)

    @patch("ai_provider.chat_completion", return_value={
        "content": "Частичный ответ",
        "metadata": {"finish_reason": "length", "completion_tokens": 750, "requested_max_tokens": 750},
    })
    def test_length_finish_reason_adds_visible_truncation_warning(self, completion):
        answer = ai_provider.answer_archive_question("Вопрос", "не идентифицирован")
        self.assertIn("Частичный ответ", answer)
        self.assertIn("Ответ мог быть обрезан лимитом генерации", answer)
        self.assertTrue(completion.call_args.kwargs["return_metadata"])

    @patch("ai_provider.requests.post")
    @patch("ai_provider.provider_config", return_value=("polza", "test-token", "https://provider.invalid", "test-model", "POLZA_API_KEY"))
    def test_chat_completion_returns_finish_reason_and_usage_when_requested(self, provider_config, post):
        response = post.return_value
        response.json.return_value = {
            "choices": [{"message": {"content": "Ответ"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 123, "completion_tokens": 750, "total_tokens": 873},
        }
        result = ai_provider.chat_completion([], max_tokens=750, return_metadata=True)
        self.assertEqual(result["content"], "Ответ")
        self.assertEqual(result["metadata"]["finish_reason"], "length")
        self.assertEqual(result["metadata"]["prompt_tokens"], 123)
        self.assertEqual(result["metadata"]["completion_tokens"], 750)
        self.assertEqual(result["metadata"]["total_tokens"], 873)
        self.assertEqual(result["metadata"]["requested_max_tokens"], 750)

    @patch("ai_provider.requests.post")
    @patch("ai_provider.provider_config", return_value=("polza", "test-token", "https://provider.invalid", "test-model", "POLZA_API_KEY"))
    @patch("ai_provider.ai_trace_log.emit_protected", side_effect=ai_provider.ai_trace_log.TraceProtectionError("trace storage unavailable"))
    def test_protected_request_trace_failure_blocks_provider_network_call(self, emit_protected, provider_config, post):
        with self.assertRaises(ai_provider.ai_trace_log.TraceProtectionError):
            ai_provider.chat_completion(
                [{"role": "user", "content": "Безопасный тестовый запрос"}],
                trace_id="trace-request-write-failure",
            )
        post.assert_not_called()
        emit_protected.assert_called_once()

    @patch("ai_provider.requests.post")
    @patch("ai_provider.provider_config", return_value=("polza", "test-token", "https://provider.invalid", "test-model", "POLZA_API_KEY"))
    @patch("ai_provider.ai_trace_log.emit_protected", side_effect=[None, ai_provider.ai_trace_log.TraceProtectionError("trace storage unavailable")])
    def test_protected_response_trace_failure_withholds_provider_response(self, emit_protected, provider_config, post):
        response = post.return_value
        response.json.return_value = {"choices": [{"message": {"content": "Ответ, который нельзя вернуть без трассы"}, "finish_reason": "stop"}], "usage": {}}
        response.raise_for_status.return_value = None
        with self.assertRaises(ai_provider.ai_trace_log.TraceProtectionError):
            ai_provider.chat_completion(
                [{"role": "user", "content": "Безопасный тестовый запрос"}],
                trace_id="trace-response-write-failure",
            )
        post.assert_called_once()
        self.assertEqual(emit_protected.call_count, 2)

    @patch("ai_provider.ai_trace_log.emit")
    @patch("ai_provider.ai_trace_log.emit_protected")
    @patch("ai_provider.chat_completion", return_value="Короткий ответ без лишнего.")
    def test_general_answer_gets_role_based_history_and_logs_model_io(self, completion, emit_protected, emit):
        history = [{"question": "У меня перхоть", "answer": "Используй лечебный шампунь."}]
        answer = ai_provider.answer_archive_question(
            "После обычного шампуня сильно чешется голова", "не идентифицирован",
            history=history, trace_id="trace-test",
        )
        self.assertEqual(answer, "Короткий ответ без лишнего.")
        messages = completion.call_args.args[0]
        self.assertEqual([m["role"] for m in messages], ["system", "user", "assistant", "user"])
        self.assertIn("После обычного шампуня", messages[-1]["content"])
        self.assertIn("а не медицинские доказательства", messages[0]["content"])
        # The only sanitization pass happens inside chat_completion (mocked here);
        # the caller passes RAW local messages. Trace diagnostics record only the
        # sanitized outbound form via the encrypted emit_protected path.
        self.assertTrue(any(call.args[1] == "general_medical.model_request" for call in emit_protected.call_args_list))
        self.assertTrue(any(call.args[1] == "general_medical.model_raw_response" for call in emit_protected.call_args_list))
        self.assertTrue(any(call.args[1] == "general_medical.response_visible" for call in emit_protected.call_args_list))
        # Exactly-once: the mocked transport bypasses deid, so the counter is not
        # incremented by this call; nothing pre-sanitizes before chat_completion.
        deid.reset_outbound_counter()
        ai_provider.answer_archive_question(
            "После обычного шампуня сильно чешется голова", "не идентифицирован",
            history=history, trace_id="trace-test-2",
        )
        self.assertEqual(deid.outbound_counter(), 0, "mocked transport path must not perform a deid pass")

    @patch("ai_provider.requests.post")
    @patch("ai_provider.provider_config", return_value=("polza", "test-token", "https://provider.invalid", "test-model", "POLZA_API_KEY"))
    def test_chat_completion_sanitizes_exactly_once_per_request(self, provider_config, post):
        response = post.return_value
        response.json.return_value = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}
        response.raise_for_status.return_value = None
        deid.reset_outbound_counter()
        with patch.dict("os.environ", {"AI_PROVIDER": "polza", "POLZA_API_KEY": "test-token",
                                       "POLZA_CHAT_COMPLETIONS_URL": "https://provider.invalid/unit"}, clear=False):
            ai_provider.chat_completion([{"role": "user", "content": "Пациент: Иванов Иван, анемия."}],
                                        deid_scope="family_test")
        self.assertEqual(deid.outbound_counter(), 1, "chat_completion must run exactly one deid pass per request")
        sent = post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertNotIn("Иванов", sent)
        self.assertIn("[PATIENT_", sent)

    @patch("ai_provider.requests.post")
    @patch("ai_provider.provider_config", return_value=("polza", "test-token", "https://provider.invalid", "test-model", "POLZA_API_KEY"))
    def test_chat_completion_retry_reuses_sanitized_payload_no_extra_pass(self, provider_config, post):
        from requests.exceptions import HTTPError
        response = post.return_value
        response.json.return_value = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}
        response.raise_for_status.return_value = None

        failing = HTTPError("429")
        failing.response = type("Resp", (), {"status_code": 429})()
        response.raise_for_status.side_effect = [failing, None]
        deid.reset_outbound_counter()
        with patch.dict("os.environ", {"AI_PROVIDER": "polza", "POLZA_API_KEY": "test-token",
                                       "POLZA_CHAT_COMPLETIONS_URL": "https://provider.invalid/unit"}, clear=False):
            ai_provider.chat_completion([{"role": "user", "content": "Пациент: Иванов, 01.03.2026."}],
                                        deid_scope="family_test")
        self.assertEqual(deid.outbound_counter(), 1, "retries must reuse the single sanitized payload")
        self.assertEqual(post.call_count, 2)
        first = post.call_args_list[0].kwargs["json"]["messages"][0]["content"]
        second = post.call_args_list[1].kwargs["json"]["messages"][0]["content"]
        self.assertEqual(first, second, "retry must send the identical sanitized payload")
        self.assertNotIn("Иванов", second)

    @patch("ai_provider.requests.post")
    @patch("ai_provider.provider_config", return_value=("polza", "test-token", "https://provider.invalid", "test-model", "POLZA_API_KEY"))
    def test_classification_flow_single_deid_pass(self, provider_config, post):
        response = post.return_value
        response.json.return_value = {"choices": [{"message": {"content": '{"category":"medical_general"}'}, "finish_reason": "stop"}], "usage": {}}
        response.raise_for_status.return_value = None
        deid.reset_outbound_counter()
        with patch.dict("os.environ", {"AI_PROVIDER": "polza", "POLZA_API_KEY": "test-token",
                                       "POLZA_CHAT_COMPLETIONS_URL": "https://provider.invalid/unit"}, clear=False):
            category = ai_provider.classify_medical_intent("Пациент: Иванов, головная боль", deid_scope="family_test")
        self.assertEqual(category, "medical_general")
        self.assertEqual(deid.outbound_counter(), 1, "classification must perform exactly one deid pass")

    @patch("ai_provider.requests.post")
    @patch("ai_provider.provider_config", return_value=("polza", "test-token", "https://provider.invalid", "test-model", "POLZA_API_KEY"))
    def test_archive_question_flow_single_deid_pass(self, provider_config, post):
        response = post.return_value
        response.json.return_value = {"choices": [{"message": {"content": "Общий ответ."}, "finish_reason": "stop"}], "usage": {}}
        response.raise_for_status.return_value = None
        deid.reset_outbound_counter()
        with patch.dict("os.environ", {"AI_PROVIDER": "polza", "POLZA_API_KEY": "test-token",
                                       "POLZA_CHAT_COMPLETIONS_URL": "https://provider.invalid/unit"}, clear=False):
            answer = ai_provider.answer_archive_question("Пациент: Иванов, анемия.", "не идентифицирован", trace_id=None)
        self.assertEqual(deid.outbound_counter(), 1, "archive Q&A must perform exactly one deid pass")
        self.assertIn("Общий ответ", answer)
        sent = post.call_args.kwargs["json"]["messages"][-1]["content"]
        self.assertNotIn("Иванов", sent)
        self.assertIn("[PATIENT_", sent)

    @patch("ai_provider.requests.post")
    @patch("ai_provider.provider_config", return_value=("polza", "test-token", "https://provider.invalid", "test-model", "POLZA_API_KEY"))
    def test_document_flow_single_deid_pass(self, provider_config, post):
        response = post.return_value
        response.json.return_value = {"choices": [{"message": {"content": "Ответ из документов."}, "finish_reason": "stop"}], "usage": {}}
        response.raise_for_status.return_value = None
        deid.reset_outbound_counter()
        with patch.dict("os.environ", {"AI_PROVIDER": "polza", "POLZA_API_KEY": "test-token",
                                       "POLZA_CHAT_COMPLETIONS_URL": "https://provider.invalid/unit"}, clear=False):
            answer = answer_question("Пациент: Иванов, анемия.", "не идентифицирован", hf_token="test-token",
                                     context="Выписка: анемия, гемоглобин 120 г/л.")
        self.assertEqual(deid.outbound_counter(), 1, "document analysis must perform exactly one deid pass")
        self.assertIn("Ответ из документов", answer)
        sent = post.call_args.kwargs["json"]["messages"][-1]["content"]
        self.assertNotIn("Иванов", sent)
        self.assertIn("[PATIENT_", sent)
        self.assertIn("120 г/л", sent)

    @patch("ai_provider.requests.post")
    @patch("ai_provider.provider_config", return_value=("polza", "test-token", "https://provider.invalid", "test-model", "POLZA_API_KEY"))
    def test_deid_blocked_fails_closed_with_no_network_and_no_pass(self, provider_config, post):
        deid.reset_outbound_counter()
        with patch.dict("os.environ", {"AI_PROVIDER": "polza", "POLZA_API_KEY": "test-token",
                                       "POLZA_CHAT_COMPLETIONS_URL": "https://provider.invalid/unit"}, clear=False):
            with self.assertRaises(ai_provider.OutboundBlocked):
                ai_provider.chat_completion([{"role": "user", "content": b"\x00binary"}], deid_scope="family_test")
        self.assertEqual(deid.outbound_counter(), 0, "blocked payload must not complete a deid pass")
        post.assert_not_called()

    def test_no_spoofable_bypass_marker_on_outbound_path(self):
        # The deid boundary is structural: no marker on a message can skip sanitization.
        import inspect
        for module in (deid, ai_provider):
            src = inspect.getsource(module)
            for marker in ("skip_deid", "bypass_deid", "already_sanitized", "no_deid", "skip_deidentification"):
                self.assertNotIn(marker, src, f"spoofable bypass marker found in {module.__name__}: {marker}")

    def test_caller_presanitization_is_detectable_as_double_pass(self):
        # A misbehaving caller that pre-sanitizes and then calls chat_completion is
        # structurally visible as a second counter increment: the boundary owns the
        # single pass, and no opt-out exists.
        response = type("Resp", (), {})()
        response.json = lambda: {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}
        response.raise_for_status = lambda: None
        deid.reset_outbound_counter()
        with patch("ai_provider.requests.post", return_value=response), \
                patch("ai_provider.provider_config", return_value=("polza", "test-token", "https://provider.invalid", "test-model", "POLZA_API_KEY")), \
                patch.dict("os.environ", {"AI_PROVIDER": "polza", "POLZA_API_KEY": "test-token",
                                          "POLZA_CHAT_COMPLETIONS_URL": "https://provider.invalid/unit"}, clear=False):
            once, _ = deid.prepare_outbound([{"role": "user", "content": "Пациент: Иванов 01.03.2026"}], scope="family_test")
            self.assertEqual(deid.outbound_counter(), 1)
            ai_provider.chat_completion(once, deid_scope="family_test")
        self.assertEqual(deid.outbound_counter(), 2, "caller pre-sanitization must be visible as an extra pass")
        self.assertNotIn("Иванов", once[0]["content"])