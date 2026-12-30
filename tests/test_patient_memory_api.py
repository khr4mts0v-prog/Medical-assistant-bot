import os
import unittest
from contextlib import ExitStack, contextmanager
from unittest.mock import call, patch

from fastapi.testclient import TestClient

os.environ.setdefault("WEB_USERNAME", "test-admin")
os.environ.setdefault("WEB_PASSWORD", "test-password-for-unit-tests")
os.environ.setdefault("WEB_SESSION_SECRET", "unit-test-session-secret-with-more-than-32-chars")
os.environ.setdefault("DEMO_USERNAME", "test")
os.environ.setdefault("DEMO_PASSWORD", "test")

import assistant_routes
import webapp


class PatientMemoryProposalApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.client = TestClient(webapp.app, base_url="https://archive.example")
        self.original_overrides = dict(webapp.app.dependency_overrides)
        webapp.app.dependency_overrides[webapp.current_user] = lambda: 123

    def tearDown(self):
        webapp.app.dependency_overrides.clear()
        webapp.app.dependency_overrides.update(self.original_overrides)

    def test_accept_action_is_scoped_to_authorized_family_and_named_patient(self):
        with (
            patch.object(assistant_routes.tenancy, "families_for_user", return_value=[{"id": 1}]),
            patch.object(assistant_routes.db, "patients", return_value=["Саша"]),
            patch.object(webapp, "is_demo_user", return_value=False),
            patch.object(assistant_routes.tenancy, "role_for_user", return_value="owner"),
            patch.object(assistant_routes.tenancy, "get_family", return_value={"id": 1}),
            patch.object(assistant_routes.patient_memory, "accept_proposal", return_value=77) as accept,
        ):
            response = self.client.post("/api/patient-memory/proposal-action", json={
                "family_id": 1, "patient": "Саша", "proposal_id": 9, "action": "accept",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "status": "accepted", "fact_id": 77})
        accept.assert_called_once_with(1, "Саша", 9, 123)

    def test_proposal_action_denies_family_outside_membership(self):
        with (
            patch.object(assistant_routes.tenancy, "families_for_user", return_value=[{"id": 1}]),
            patch.object(assistant_routes.patient_memory, "accept_proposal") as accept,
        ):
            response = self.client.post("/api/patient-memory/proposal-action", json={
                "family_id": 2, "patient": "Саша", "proposal_id": 9, "action": "accept",
            })
        self.assertEqual(response.status_code, 403)
        accept.assert_not_called()

    def test_proposal_action_rejects_patient_not_in_family(self):
        with (
            patch.object(assistant_routes.tenancy, "families_for_user", return_value=[{"id": 1}]),
            patch.object(assistant_routes.db, "patients", return_value=["Маша"]),
            patch.object(webapp, "is_demo_user", return_value=False),
            patch.object(assistant_routes.tenancy, "role_for_user", return_value="owner"),
            patch.object(assistant_routes.tenancy, "get_family", return_value={"id": 1}),
            patch.object(assistant_routes.patient_memory, "accept_proposal") as accept,
        ):
            response = self.client.post("/api/patient-memory/proposal-action", json={
                "family_id": 1, "patient": "Саша", "proposal_id": 9, "action": "accept",
            })
        self.assertEqual(response.status_code, 400)
        accept.assert_not_called()

    def test_reject_action_never_calls_accept(self):
        with (
            patch.object(assistant_routes.tenancy, "families_for_user", return_value=[{"id": 1}]),
            patch.object(assistant_routes.db, "patients", return_value=["Саша"]),
            patch.object(webapp, "is_demo_user", return_value=False),
            patch.object(assistant_routes.tenancy, "role_for_user", return_value="owner"),
            patch.object(assistant_routes.tenancy, "get_family", return_value={"id": 1}),
            patch.object(assistant_routes.patient_memory, "reject_proposal") as reject,
            patch.object(assistant_routes.patient_memory, "accept_proposal") as accept,
        ):
            response = self.client.post("/api/patient-memory/proposal-action", json={
                "family_id": 1, "patient": "Саша", "proposal_id": 9, "action": "reject",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "status": "rejected"})
        reject.assert_called_once_with(1, "Саша", 9)
        accept.assert_not_called()


    def test_intelligent_search_passes_confirmed_patient_memory_to_answer_generation(self):
        from datetime import date
        accepted_text = "Пользователь подтвердил длительный приём препарата X"
        snapshot = {
            "patient": "Саша",
            "profile": {},
            "document_count": 0,
            "documents": [],
            "lab_results": [],
            "diagnoses_mentioned": [],
            "medications_mentioned": [],
            "manual_facts": [{
                "id": 77, "text": accepted_text, "category": "medication",
                "date": date.today().isoformat(), "memory_key": "medication",
                "origin": "approved_document", "status": "active",
                "source": {"document_id": 55, "name": "Выписка", "date": "2026-10-01", "kind": "выписка"},
                "created_by": 123, "created_at": "2026-10-20T07:00:00Z",
                "updated_at": "2026-10-20T07:00:00Z",
            }],
            "pending_proposals": [],
        }
        captured = {}

        def fake_answer(question, people, rows, history, memory_context="", trace_id=None,
                       deid_scope=None, **kwargs):
            captured["question"] = question
            captured["people"] = people
            captured["memory_context"] = memory_context
            captured["deid_scope"] = deid_scope
            return {
                "answer": "Ответ подготовлен с учётом подтверждённой памяти.",
                "missing_documents": [], "limitations": [],
                "data_completeness": "complete", "memory_updates": [],
            }

        with (
            patch.object(assistant_routes.tenancy, "families_for_user", return_value=[{"id": 1}]),
            patch.object(assistant_routes.tenancy, "role_for_user", return_value="owner"),
            patch.object(assistant_routes.tenancy, "get_family", return_value={"id": 1, "name": "Дом"}),
            patch.object(assistant_routes.db, "patients", return_value=["Саша"]),
            patch.object(assistant_routes.db, "patient_records", return_value=[{"name": "Саша", "aliases": []}]),
            patch.object(assistant_routes, "provider_config", return_value=("test", "test-token", "", "test-model", "")),
            patch.object(assistant_routes, "_planner", return_value={"search_terms": [], "document_types": [], "allow_full_history": False, "original_question": ""}),
            patch.object(assistant_routes, "_retrieve", return_value=[]),
            patch.object(assistant_routes.patient_memory, "get_snapshot", return_value=snapshot),
            patch.object(assistant_routes, "_structured_archive_answer", side_effect=fake_answer),
            patch.object(assistant_routes.patient_memory, "get_proposals", return_value=[]),
            patch.object(assistant_routes.ai_trace_log, "start", return_value="test-trace"),
            patch.object(assistant_routes.ai_trace_log, "emit"),
            patch.object(assistant_routes.ai_trace_log, "emit_protected"),
            patch.object(assistant_routes.ai_interaction_log, "record"),
        ):
            response = self.client.post("/api/intelligent-search", json={
                "family_id": 1, "patient_scope": "Саша",
                "query": "Что известно о Саше и препарате?",
            })

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["mode"], "analysis")
        self.assertEqual(captured["people"], ["Саша"])
        self.assertIn(accepted_text, captured["memory_context"])
        self.assertIn("документ ID 55", captured["memory_context"])
        self.assertNotIn("другой пациент", captured["memory_context"].casefold())


    def test_explicit_allergy_command_with_dative_patient_name_creates_pending_proposal_locally(self):
        """A command such as 'Запиши Олегу ... аллергию на кошек' must not go to a model."""
        with (
            patch.object(assistant_routes.tenancy, "families_for_user", return_value=[{"id": 1}]),
            patch.object(assistant_routes.tenancy, "role_for_user", return_value="owner"),
            patch.object(assistant_routes.tenancy, "get_family", return_value={"id": 1, "name": "Дом"}),
            patch.object(assistant_routes.db, "patients", return_value=["Храмцов Олег Михайлович"]),
            patch.object(assistant_routes.db, "patient_records", return_value=[{"name": "Храмцов Олег Михайлович", "aliases": []}]),
            patch.object(assistant_routes.patient_memory, "propose_fact", return_value={"id": 91, "text": "Аллергия: кошек"}) as propose,
            patch.object(assistant_routes.ai_trace_log, "start", return_value="allergy-test-trace"),
            patch.object(assistant_routes.ai_trace_log, "emit"),
            patch.object(assistant_routes, "_planner", side_effect=AssertionError("planner must not be called")) as planner,
        ):
            response = self.client.post("/api/intelligent-search", json={
                "family_id": 1,
                "query": "Запиши Олегу в память аллергию на кошек",
            })

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["mode"], "memory_update")
        self.assertIn("предложение", body["answer"].casefold())
        self.assertEqual(body["memory_proposals"][0]["id"], 91)
        propose.assert_called_once()
        planner.assert_not_called()
        args, kwargs = propose.call_args
        self.assertEqual(args[0:2], (1, "Храмцов Олег Михайлович"))
        self.assertEqual(args[2:4], ("Аллергия: кошек", "note"))
        self.assertEqual(kwargs["memory_key"], "allergy")
        self.assertEqual(kwargs["actor_id"], 123)

    def test_explicit_allergy_command_without_unambiguous_patient_asks_for_target(self):
        with (
            patch.object(assistant_routes.tenancy, "families_for_user", return_value=[{"id": 1}]),
            patch.object(assistant_routes.tenancy, "role_for_user", return_value="owner"),
            patch.object(assistant_routes.tenancy, "get_family", return_value={"id": 1, "name": "Дом"}),
            patch.object(assistant_routes.db, "patients", return_value=["Олег", "Саша"]),
            patch.object(assistant_routes.db, "patient_records", return_value=[{"name": "Олег", "aliases": []}, {"name": "Саша", "aliases": []}]),
            patch.object(assistant_routes.patient_memory, "propose_fact") as propose,
            patch.object(assistant_routes.ai_trace_log, "start", return_value="allergy-ambiguous-trace"),
            patch.object(assistant_routes.ai_trace_log, "emit"),
        ):
            response = self.client.post("/api/intelligent-search", json={
                "family_id": 1,
                "query": "Запиши в память аллергию на кошек",
            })

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["mode"], "memory_clarification")
        self.assertIn("для какого пациента", response.json()["answer"])
        propose.assert_not_called()


if __name__ == "__main__":
    unittest.main()


@contextmanager
def _patch_patient_memory_access(family_ids=(1,), patient="Саша", patients=None, role="owner", family=None):
    """Patch tenancy/db/guard lookups so route tests never touch real data."""
    families = [{"id": int(fid)} for fid in family_ids]
    family_obj = family if family is not None else {"id": int(family_ids[0]) if family_ids else 0}
    stack = ExitStack()
    stack.enter_context(patch.object(assistant_routes.tenancy, "families_for_user", return_value=families))
    stack.enter_context(patch.object(assistant_routes.db, "patients", return_value=patients if patients is not None else [patient]))
    stack.enter_context(patch.object(webapp, "is_demo_user", return_value=False))
    stack.enter_context(patch.object(assistant_routes.tenancy, "role_for_user", return_value=role))
    stack.enter_context(patch.object(assistant_routes.tenancy, "get_family", return_value=family_obj))
    try:
        yield
    finally:
        stack.close()


def _valid_edit_payload(**overrides):
    payload = {"family_id": 1, "patient": "Саша", "fact_key": "medication::morning", "action": "correct",
               "replacement": "2 раза в день", "unit": "мг", "note": "после еды"}
    payload.update(overrides)
    return payload


def _assert_html_400(response):
    unittest.TestCase().assertEqual(response.status_code, 400, response.text)
    unittest.TestCase().assertNotEqual(response.status_code, 422)
    unittest.TestCase().assertTrue(response.headers["content-type"].startswith("text/html"), response.headers["content-type"])
    unittest.TestCase().assertIn("Не указаны обязательные поля", response.text)
    unittest.TestCase().assertNotIn("\"detail\"", response.text)


def _assert_json_400(response, expected_detail_fragment=None):
    unittest.TestCase().assertEqual(response.status_code, 400, response.text)
    unittest.TestCase().assertNotEqual(response.status_code, 422)
    unittest.TestCase().assertTrue(response.headers["content-type"].startswith("application/json"), response.headers["content-type"])
    body = response.json()
    unittest.TestCase().assertIn("detail", body)
    if expected_detail_fragment is not None:
        unittest.TestCase().assertIn(expected_detail_fragment, body["detail"])


class PatientMemoryProposalApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.client = TestClient(webapp.app, base_url="https://archive.example")
        self.original_overrides = dict(webapp.app.dependency_overrides)
        webapp.app.dependency_overrides[webapp.current_user] = lambda: 123

    def tearDown(self):
        webapp.app.dependency_overrides.clear()
        webapp.app.dependency_overrides.update(self.original_overrides)

    def test_accept_action_is_scoped_to_authorized_family_and_named_patient(self):
        with (
            patch.object(assistant_routes.tenancy, "families_for_user", return_value=[{"id": 1}]),
            patch.object(assistant_routes.db, "patients", return_value=["Саша"]),
            patch.object(webapp, "is_demo_user", return_value=False),
            patch.object(assistant_routes.tenancy, "role_for_user", return_value="owner"),
            patch.object(assistant_routes.tenancy, "get_family", return_value={"id": 1}),
            patch.object(assistant_routes.patient_memory, "accept_proposal", return_value=77) as accept,
        ):
            response = self.client.post("/api/patient-memory/proposal-action", json={
                "family_id": 1, "patient": "Саша", "proposal_id": 9, "action": "accept",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "status": "accepted", "fact_id": 77})
        accept.assert_called_once_with(1, "Саша", 9, 123)

    def test_proposal_action_denies_family_outside_membership(self):
        with (
            patch.object(assistant_routes.tenancy, "families_for_user", return_value=[{"id": 1}]),
            patch.object(assistant_routes.patient_memory, "accept_proposal") as accept,
        ):
            response = self.client.post("/api/patient-memory/proposal-action", json={
                "family_id": 2, "patient": "Саша", "proposal_id": 9, "action": "accept",
            })
        self.assertEqual(response.status_code, 403)
        accept.assert_not_called()

    def test_proposal_action_rejects_patient_not_in_family(self):
        with (
            patch.object(assistant_routes.tenancy, "families_for_user", return_value=[{"id": 1}]),
            patch.object(assistant_routes.db, "patients", return_value=["Маша"]),
            patch.object(webapp, "is_demo_user", return_value=False),
            patch.object(assistant_routes.tenancy, "role_for_user", return_value="owner"),
            patch.object(assistant_routes.tenancy, "get_family", return_value={"id": 1}),
            patch.object(assistant_routes.patient_memory, "accept_proposal") as accept,
        ):
            response = self.client.post("/api/patient-memory/proposal-action", json={
                "family_id": 1, "patient": "Саша", "proposal_id": 9, "action": "accept",
            })
        self.assertEqual(response.status_code, 400)
        accept.assert_not_called()

    def test_reject_action_never_calls_accept(self):
        with (
            patch.object(assistant_routes.tenancy, "families_for_user", return_value=[{"id": 1}]),
            patch.object(assistant_routes.db, "patients", return_value=["Саша"]),
            patch.object(webapp, "is_demo_user", return_value=False),
            patch.object(assistant_routes.tenancy, "role_for_user", return_value="owner"),
            patch.object(assistant_routes.tenancy, "get_family", return_value={"id": 1}),
            patch.object(assistant_routes.patient_memory, "reject_proposal") as reject,
            patch.object(assistant_routes.patient_memory, "accept_proposal") as accept,
        ):
            response = self.client.post("/api/patient-memory/proposal-action", json={
                "family_id": 1, "patient": "Саша", "proposal_id": 9, "action": "reject",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "status": "rejected"})
        reject.assert_called_once_with(1, "Саша", 9)
        accept.assert_not_called()

    def test_intelligent_search_passes_confirmed_patient_memory_to_answer_generation(self):
        from datetime import date
        accepted_text = "Пользователь подтвердил длительный приём препарата X"
        snapshot = {
            "patient": "Саша",
            "profile": {},
            "document_count": 0,
            "documents": [],
            "lab_results": [],
            "diagnoses_mentioned": [],
            "medications_mentioned": [],
            "manual_facts": [{
                "id": 77, "text": accepted_text, "category": "medication",
                "date": date.today().isoformat(), "memory_key": "medication",
                "origin": "approved_document", "status": "active",
                "source": {"document_id": 55, "name": "Выписка", "date": "2026-10-01", "kind": "выписка"},
                "created_by": 123, "created_at": "2026-10-20T07:00:00Z",
                "updated_at": "2026-10-20T07:00:00Z",
            }],
            "pending_proposals": [],
        }
        captured = {}

        def fake_answer(question, people, rows, history, memory_context="", trace_id=None, deid_scope=None):
            captured["question"] = question
            captured["people"] = people
            captured["memory_context"] = memory_context
            captured["deid_scope"] = deid_scope
            return {
                "answer": "Ответ подготовлен с учётом подтверждённой памяти.",
                "missing_documents": [], "limitations": [],
                "data_completeness": "complete", "memory_updates": [],
            }

        with (
            patch.object(assistant_routes.tenancy, "families_for_user", return_value=[{"id": 1}]),
            patch.object(assistant_routes.tenancy, "role_for_user", return_value="owner"),
            patch.object(assistant_routes.tenancy, "get_family", return_value={"id": 1, "name": "Дом"}),
            patch.object(assistant_routes.db, "patients", return_value=["Саша"]),
            patch.object(assistant_routes.db, "patient_records", return_value=[{"name": "Саша", "aliases": []}]),
            patch.object(assistant_routes, "provider_config", return_value=("test", "test-token", "", "test-model", "")),
            patch.object(assistant_routes, "_planner", return_value={"search_terms": [], "document_types": [], "allow_full_history": False, "original_question": ""}),
            patch.object(assistant_routes, "_retrieve", return_value=[]),
            patch.object(assistant_routes.patient_memory, "get_snapshot", return_value=snapshot),
            patch.object(assistant_routes, "_structured_archive_answer", side_effect=fake_answer),
            patch.object(assistant_routes.patient_memory, "get_proposals", return_value=[]),
            patch.object(assistant_routes.ai_trace_log, "start", return_value="test-trace"),
            patch.object(assistant_routes.ai_trace_log, "emit"),
            patch.object(assistant_routes.ai_trace_log, "emit_protected"),
            patch.object(assistant_routes.ai_interaction_log, "record"),
        ):
            response = self.client.post("/api/intelligent-search", json={
                "family_id": 1, "patient_scope": "Саша",
                "query": "Что известно о Саше и препарате?",
            })

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["mode"], "analysis")
        self.assertEqual(captured["people"], ["Саша"])
        self.assertIn(accepted_text, captured["memory_context"])
        self.assertIn("документ ID 55", captured["memory_context"])
        self.assertNotIn("другой пациент", captured["memory_context"].casefold())


class PatientMemoryHtmlRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(webapp.app, base_url="https://archive.example")
        self.original_overrides = dict(webapp.app.dependency_overrides)
        webapp.app.dependency_overrides[webapp.current_user] = lambda: 123

    def tearDown(self):
        webapp.app.dependency_overrides.clear()
        webapp.app.dependency_overrides.update(self.original_overrides)

    def test_manual_memory_html_form_submits_hidden_family_and_patient_fields(self):
        with (
            patch.object(assistant_routes.tenancy, "families_for_user", return_value=[{"id": 1}]),
            patch.object(assistant_routes.db, "patients", return_value=["Саша"]),
            patch.object(webapp, "is_demo_user", return_value=False),
            patch.object(assistant_routes.tenancy, "role_for_user", return_value="owner"),
            patch.object(assistant_routes.tenancy, "get_family", return_value={"id": 1}),
            patch.object(assistant_routes.patient_memory, "get_snapshot", return_value={"manual_facts": [], "pending_proposals": [], "profile": {}, "documents": [], "lab_results": [], "diagnoses_mentioned": [], "medications_mentioned": [], "limitations": [], "document_count": 0}),
            patch.object(assistant_routes.patient_memory, "get_manual_facts", return_value=[]),
            patch.object(assistant_routes.patient_memory, "add_manual_fact") as add_fact,
        ):
            page = self.client.get("/patient-memory?family_id=1&patient=%D0%A1%D0%B0%D1%88%D0%B0")
            self.assertEqual(page.status_code, 200, page.text)
            self.assertIn('name="family_id" value="1"', page.text)
            self.assertIn('name="patient" value="Саша"', page.text)
            response = self.client.post("/patient-memory/manual/add", data={
                "family_id": "1", "patient": "Саша", "category": "note",
                "fact_date": "", "text": "Проверка ручного добавления через HTML-форму",
            }, follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        self.assertIn("family_id=1", response.headers["location"])
        add_fact.assert_called_once_with(1, "Саша", "Проверка ручного добавления через HTML-форму", "note", "", 123)

    def test_html_edit_valid_form_returns_303_and_calls_save_edit_with_expected_values(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "save_edit") as save_edit:
            response = self.client.post("/patient-memory/edit",
                                        data=_valid_edit_payload(),
                                        follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        self.assertTrue(response.headers["location"].startswith("/patient-memory?family_id=1&patient="))
        save_edit.assert_called_once_with(1, "Саша", "medication::morning", "correct",
                                          "2 раза в день", "мг", "после еды")

    def test_html_edit_accepts_json_body_through_shared_payload_parser(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "save_edit") as save_edit:
            response = self.client.post("/patient-memory/edit",
                                        json=_valid_edit_payload(),
                                        follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        save_edit.assert_called_once_with(1, "Саша", "medication::morning", "correct",
                                          "2 раза в день", "мг", "после еды")

    def test_html_edit_missing_required_fields_return_readable_html_400(self):
        response = self.client.post("/patient-memory/edit", data={"family_id": 1}, follow_redirects=False)
        _assert_html_400(response)

    def test_html_edit_unknown_action_returns_html_400(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "save_edit") as save_edit:
            response = self.client.post("/patient-memory/edit",
                                        data=_valid_edit_payload(action="bogus"),
                                        follow_redirects=False)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        self.assertIn("Неизвестное действие с записью памяти", response.text)
        save_edit.assert_not_called()

    def test_html_edit_foreign_family_preserves_403_and_does_not_mutate(self):
        with _patch_patient_memory_access(family_ids=(1,)), \
             patch.object(assistant_routes.patient_memory, "save_edit") as save_edit:
            response = self.client.post("/patient-memory/edit",
                                        data=_valid_edit_payload(family_id=2),
                                        follow_redirects=False)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertNotEqual(response.status_code, 400)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        self.assertIn("Нет доступа к этому семейному архиву", response.text)
        save_edit.assert_not_called()

    def test_html_edit_family_guard_denial_preserves_403(self):
        with _patch_patient_memory_access(role=None), \
             patch.object(assistant_routes.patient_memory, "save_edit") as save_edit:
            response = self.client.post("/patient-memory/edit",
                                        data=_valid_edit_payload(),
                                        follow_redirects=False)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertNotEqual(response.status_code, 400)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        save_edit.assert_not_called()

    def test_html_edit_patient_outside_family_returns_400_html_and_does_not_mutate(self):
        with _patch_patient_memory_access(patients=["Маша"]), \
             patch.object(assistant_routes.patient_memory, "save_edit") as save_edit:
            response = self.client.post("/patient-memory/edit",
                                        data=_valid_edit_payload(),
                                        follow_redirects=False)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        self.assertIn("Выбранный пациент не найден в этом архиве", response.text)
        save_edit.assert_not_called()

    def test_html_edit_non_integer_family_id_returns_html_400_not_500(self):
        response = self.client.post("/patient-memory/edit",
                                    data={"family_id": "abc", "patient": "Саша", "fact_key": "k", "action": "correct"},
                                    follow_redirects=False)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertNotEqual(response.status_code, 500)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))

    def test_html_routes_missing_required_fields_return_html_400(self):
        cases = [
            ("/patient-memory/edit", {"family_id": 1}),
            ("/patient-memory/manual/add", {"family_id": 1}),
            ("/patient-memory/manual/update", {"family_id": 1}),
            ("/patient-memory/manual/delete", {"family_id": 1}),
            ("/patient-memory/proposal-action", {"family_id": 1}),
        ]
        for url, payload in cases:
            with self.subTest(url=url):
                response = self.client.post(url, data=payload, follow_redirects=False)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertNotEqual(response.status_code, 422)
                self.assertTrue(response.headers["content-type"].startswith("text/html"), response.headers["content-type"])
                self.assertIn("Не указаны обязательные поля", response.text)
                self.assertNotIn("\"detail\"", response.text)

    def test_html_routes_foreign_family_preserves_403_for_all_mutation_endpoints(self):
        cases = [
            ("/patient-memory/edit", _valid_edit_payload(family_id=2), "save_edit"),
            ("/patient-memory/manual/add", {"family_id": 2, "patient": "Саша", "text": "текст"}, "add_manual_fact"),
            ("/patient-memory/manual/update", {"family_id": 2, "patient": "Саша", "fact_id": 7, "text": "текст"}, "update_manual_fact"),
            ("/patient-memory/manual/delete", {"family_id": 2, "patient": "Саша", "fact_id": 7}, "delete_manual_fact"),
            ("/patient-memory/proposal-action", {"family_id": 2, "patient": "Саша", "proposal_id": 9, "action": "accept"}, "accept_proposal"),
        ]
        for url, payload, method_name in cases:
            with self.subTest(url=url):
                with _patch_patient_memory_access(family_ids=(1,)), \
                     patch.object(assistant_routes.patient_memory, method_name) as mutation:
                    response = self.client.post(url, data=payload, follow_redirects=False)
                self.assertEqual(response.status_code, 403, response.text)
                self.assertNotEqual(response.status_code, 400)
                self.assertTrue(response.headers["content-type"].startswith("text/html"), response.headers["content-type"])
                mutation.assert_not_called()

    def test_html_manual_add_valid_returns_303_and_calls_add_manual_fact(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "add_manual_fact") as add_manual_fact:
            response = self.client.post("/patient-memory/manual/add",
                                        data={"family_id": 1, "patient": "Саша", "text": "текст",
                                              "category": "diagnosis", "fact_date": "2026-10-01"},
                                        follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        add_manual_fact.assert_called_once_with(1, "Саша", "текст", "diagnosis", "2026-10-01", 123)

    def test_html_manual_add_missing_text_returns_html_400(self):
        response = self.client.post("/patient-memory/manual/add",
                                    data={"family_id": 1, "patient": "Саша", "text": "   "},
                                    follow_redirects=False)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        self.assertIn("Не указаны обязательные поля", response.text)

    def test_html_manual_update_valid_returns_303_and_calls_update_manual_fact(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "update_manual_fact") as update_manual_fact:
            response = self.client.post("/patient-memory/manual/update",
                                        data={"family_id": 1, "patient": "Саша", "fact_id": 7, "text": "текст"},
                                        follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        update_manual_fact.assert_called_once_with(1, "Саша", 7, "текст", "note", "", 123)

    def test_html_manual_update_invalid_fact_id_returns_html_400_not_500(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "update_manual_fact") as update_manual_fact:
            response = self.client.post("/patient-memory/manual/update",
                                        data={"family_id": 1, "patient": "Саша", "fact_id": "abc", "text": "текст"},
                                        follow_redirects=False)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertNotEqual(response.status_code, 500)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        update_manual_fact.assert_not_called()

    def test_html_manual_delete_valid_returns_303_and_calls_delete_manual_fact(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "delete_manual_fact") as delete_manual_fact:
            response = self.client.post("/patient-memory/manual/delete",
                                        data={"family_id": 1, "patient": "Саша", "fact_id": 7},
                                        follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        delete_manual_fact.assert_called_once_with(1, "Саша", 7)

    def test_html_manual_delete_invalid_fact_id_returns_html_400_not_500(self):
        response = self.client.post("/patient-memory/manual/delete",
                                    data={"family_id": 1, "patient": "Саша", "fact_id": "abc"},
                                    follow_redirects=False)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertNotEqual(response.status_code, 500)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))

    def test_html_proposal_action_accept_returns_303_and_calls_accept_proposal(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "accept_proposal") as accept_proposal:
            response = self.client.post("/patient-memory/proposal-action",
                                        data={"family_id": 1, "patient": "Саша", "proposal_id": 9, "action": "accept"},
                                        follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        accept_proposal.assert_called_once_with(1, "Саша", 9, 123)

    def test_html_proposal_action_reject_returns_303_and_calls_reject_proposal_only(self):
        with _patch_patient_memory_access(), \
             patch.object(assistant_routes.patient_memory, "reject_proposal") as reject_proposal, \
             patch.object(assistant_routes.patient_memory, "accept_proposal") as accept_proposal:
            response = self.client.post("/patient-memory/proposal-action",
                                        data={"family_id": 1, "patient": "Саша", "proposal_id": 9, "action": "reject"},
                                        follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        reject_proposal.assert_called_once_with(1, "Саша", 9)
        accept_proposal.assert_not_called()

    def test_html_proposal_action_invalid_proposal_id_returns_html_400_not_500(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "accept_proposal") as accept_proposal:
            response = self.client.post("/patient-memory/proposal-action",
                                        data={"family_id": 1, "patient": "Саша", "proposal_id": "abc", "action": "accept"},
                                        follow_redirects=False)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertNotEqual(response.status_code, 500)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        accept_proposal.assert_not_called()


class PatientMemoryJsonRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(webapp.app, base_url="https://archive.example")
        self.original_overrides = dict(webapp.app.dependency_overrides)
        webapp.app.dependency_overrides[webapp.current_user] = lambda: 123

    def tearDown(self):
        webapp.app.dependency_overrides.clear()
        webapp.app.dependency_overrides.update(self.original_overrides)

    def test_json_edit_valid_returns_success_and_calls_save_edit(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "save_edit") as save_edit:
            response = self.client.post("/api/patient-memory/edit", json=_valid_edit_payload())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"ok": True, "status": "saved", "family_id": 1, "patient": "Саша",
                                          "fact_key": "medication::morning", "action": "correct"})
        save_edit.assert_called_once_with(1, "Саша", "medication::morning", "correct",
                                          "2 раза в день", "мг", "после еды")

    def test_json_edit_accepts_form_body_through_shared_payload_parser(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "save_edit") as save_edit:
            response = self.client.post("/api/patient-memory/edit", data=_valid_edit_payload())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "saved")
        save_edit.assert_called_once()

    def test_json_edit_missing_fields_return_structured_400(self):
        response = self.client.post("/api/patient-memory/edit", json={"family_id": 1})
        _assert_json_400(response, "Не указаны обязательные поля")

    def test_json_edit_malformed_json_body_returns_400(self):
        response = self.client.post("/api/patient-memory/edit", content="not json",
                                    headers={"content-type": "application/json"})
        _assert_json_400(response)

    def test_json_edit_non_dict_json_body_returns_400(self):
        response = self.client.post("/api/patient-memory/edit", json=["a", "b"])
        _assert_json_400(response)

    def test_json_edit_foreign_family_returns_403_and_does_not_mutate(self):
        with _patch_patient_memory_access(family_ids=(1,)), \
             patch.object(assistant_routes.patient_memory, "save_edit") as save_edit:
            response = self.client.post("/api/patient-memory/edit", json=_valid_edit_payload(family_id=2))
        self.assertEqual(response.status_code, 403, response.text)
        self.assertNotEqual(response.status_code, 400)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        self.assertEqual(response.json()["detail"], "Нет доступа к этому семейному архиву")
        save_edit.assert_not_called()

    def test_json_edit_family_guard_denial_preserves_403(self):
        with _patch_patient_memory_access(role=None), patch.object(assistant_routes.patient_memory, "save_edit") as save_edit:
            response = self.client.post("/api/patient-memory/edit", json=_valid_edit_payload())
        self.assertEqual(response.status_code, 403, response.text)
        self.assertNotEqual(response.status_code, 400)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        save_edit.assert_not_called()

    def test_json_edit_patient_outside_family_returns_400_and_does_not_mutate(self):
        with _patch_patient_memory_access(patients=["Маша"]), \
             patch.object(assistant_routes.patient_memory, "save_edit") as save_edit:
            response = self.client.post("/api/patient-memory/edit", json=_valid_edit_payload())
        self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        self.assertIn("Выбранный пациент не найден в этом архиве", response.json()["detail"])
        save_edit.assert_not_called()

    def test_json_edit_non_integer_family_id_returns_400_not_500(self):
        response = self.client.post("/api/patient-memory/edit",
                                    json={"family_id": "abc", "patient": "Саша", "fact_key": "k", "action": "correct"})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertNotEqual(response.status_code, 500)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))

    def test_json_edit_unknown_action_returns_400(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "save_edit") as save_edit:
            response = self.client.post("/api/patient-memory/edit", json=_valid_edit_payload(action="bogus"))
        self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        save_edit.assert_not_called()

    def test_json_manual_add_valid_calls_add_manual_fact_only_after_checks(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "add_manual_fact") as add_manual_fact:
            response = self.client.post("/api/patient-memory/manual-add",
                                        json={"family_id": 1, "patient": "Саша", "text": "текст",
                                              "category": "diagnosis", "fact_date": "2026-10-01"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"ok": True, "status": "added", "family_id": 1, "patient": "Саша"})
        add_manual_fact.assert_called_once_with(1, "Саша", "текст", "diagnosis", "2026-10-01", 123)

    def test_json_manual_add_missing_and_empty_text_return_structured_400(self):
        response = self.client.post("/api/patient-memory/manual-add", json={"family_id": 1, "patient": "Саша"})
        _assert_json_400(response, "Не указаны обязательные поля")
        response = self.client.post("/api/patient-memory/manual-add",
                                    json={"family_id": 1, "patient": "Саша", "text": "   "})
        _assert_json_400(response, "текст записи")

    def test_json_manual_add_foreign_family_returns_403_and_does_not_mutate(self):
        with _patch_patient_memory_access(family_ids=(1,)), \
             patch.object(assistant_routes.patient_memory, "add_manual_fact") as add_manual_fact:
            response = self.client.post("/api/patient-memory/manual-add",
                                        json={"family_id": 2, "patient": "Саша", "text": "текст"})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        add_manual_fact.assert_not_called()

    def test_json_manual_add_patient_outside_family_returns_400_and_does_not_mutate(self):
        with _patch_patient_memory_access(patients=["Маша"]), \
             patch.object(assistant_routes.patient_memory, "add_manual_fact") as add_manual_fact:
            response = self.client.post("/api/patient-memory/manual-add",
                                        json={"family_id": 1, "patient": "Саша", "text": "текст"})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        add_manual_fact.assert_not_called()

    def test_json_manual_update_valid_calls_update_manual_fact(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "update_manual_fact") as update_manual_fact:
            response = self.client.post("/api/patient-memory/manual-update",
                                        json={"family_id": 1, "patient": "Саша", "fact_id": 7, "text": "текст"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"ok": True, "status": "updated", "family_id": 1, "patient": "Саша", "fact_id": 7})
        update_manual_fact.assert_called_once_with(1, "Саша", 7, "текст", "note", "", 123)

    def test_json_manual_update_invalid_fact_id_returns_400_not_500(self):
        with patch.object(assistant_routes.patient_memory, "update_manual_fact") as update_manual_fact:
            response = self.client.post("/api/patient-memory/manual-update",
                                        json={"family_id": 1, "patient": "Саша", "fact_id": "abc", "text": "текст"})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertNotEqual(response.status_code, 500)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        update_manual_fact.assert_not_called()

    def test_json_manual_update_foreign_family_returns_403_and_does_not_mutate(self):
        with _patch_patient_memory_access(family_ids=(1,)), \
             patch.object(assistant_routes.patient_memory, "update_manual_fact") as update_manual_fact:
            response = self.client.post("/api/patient-memory/manual-update",
                                        json={"family_id": 2, "patient": "Саша", "fact_id": 7, "text": "текст"})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        update_manual_fact.assert_not_called()

    def test_json_manual_update_patient_outside_family_returns_400_and_does_not_mutate(self):
        with _patch_patient_memory_access(patients=["Маша"]), \
             patch.object(assistant_routes.patient_memory, "update_manual_fact") as update_manual_fact:
            response = self.client.post("/api/patient-memory/manual-update",
                                        json={"family_id": 1, "patient": "Саша", "fact_id": 7, "text": "текст"})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        update_manual_fact.assert_not_called()

    def test_json_manual_delete_valid_calls_delete_manual_fact(self):
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "delete_manual_fact") as delete_manual_fact:
            response = self.client.post("/api/patient-memory/manual-delete",
                                        json={"family_id": 1, "patient": "Саша", "fact_id": 7})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"ok": True, "status": "deleted", "family_id": 1, "patient": "Саша", "fact_id": 7})
        delete_manual_fact.assert_called_once_with(1, "Саша", 7)

    def test_json_manual_delete_invalid_fact_id_returns_400_not_500(self):
        response = self.client.post("/api/patient-memory/manual-delete",
                                    json={"family_id": 1, "patient": "Саша", "fact_id": "abc"})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertNotEqual(response.status_code, 500)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))

    def test_json_manual_delete_foreign_family_returns_403_and_does_not_mutate(self):
        with _patch_patient_memory_access(family_ids=(1,)), \
             patch.object(assistant_routes.patient_memory, "delete_manual_fact") as delete_manual_fact:
            response = self.client.post("/api/patient-memory/manual-delete",
                                        json={"family_id": 2, "patient": "Саша", "fact_id": 7})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        delete_manual_fact.assert_not_called()

    def test_json_manual_delete_patient_outside_family_returns_400_and_does_not_mutate(self):
        with _patch_patient_memory_access(patients=["Маша"]), \
             patch.object(assistant_routes.patient_memory, "delete_manual_fact") as delete_manual_fact:
            response = self.client.post("/api/patient-memory/manual-delete",
                                        json={"family_id": 1, "patient": "Саша", "fact_id": 7})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        delete_manual_fact.assert_not_called()

    def test_json_proposal_action_accept_returns_accepted_fact_id(self):
        with _patch_patient_memory_access(), \
             patch.object(assistant_routes.patient_memory, "accept_proposal", return_value=77) as accept_proposal:
            response = self.client.post("/api/patient-memory/proposal-action",
                                        json={"family_id": 1, "patient": "Саша", "proposal_id": 9, "action": "accept"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"ok": True, "status": "accepted", "fact_id": 77})
        accept_proposal.assert_called_once_with(1, "Саша", 9, 123)

    def test_json_proposal_action_reject_returns_rejected_and_never_mutates(self):
        with _patch_patient_memory_access(), \
             patch.object(assistant_routes.patient_memory, "reject_proposal") as reject_proposal, \
             patch.object(assistant_routes.patient_memory, "accept_proposal") as accept_proposal:
            response = self.client.post("/api/patient-memory/proposal-action",
                                        json={"family_id": 1, "patient": "Саша", "proposal_id": 9, "action": "reject"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"ok": True, "status": "rejected"})
        reject_proposal.assert_called_once_with(1, "Саша", 9)
        accept_proposal.assert_not_called()

    def test_json_proposal_action_foreign_family_returns_403_and_never_mutates(self):
        with _patch_patient_memory_access(family_ids=(1,)), \
             patch.object(assistant_routes.patient_memory, "accept_proposal") as accept_proposal, \
             patch.object(assistant_routes.patient_memory, "reject_proposal") as reject_proposal:
            response = self.client.post("/api/patient-memory/proposal-action",
                                        json={"family_id": 2, "patient": "Саша", "proposal_id": 9, "action": "accept"})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        accept_proposal.assert_not_called()
        reject_proposal.assert_not_called()

    def test_json_proposal_action_patient_outside_family_returns_400_and_never_mutates(self):
        with _patch_patient_memory_access(patients=["Маша"]), \
             patch.object(assistant_routes.patient_memory, "accept_proposal") as accept_proposal, \
             patch.object(assistant_routes.patient_memory, "reject_proposal") as reject_proposal:
            response = self.client.post("/api/patient-memory/proposal-action",
                                        json={"family_id": 1, "patient": "Саша", "proposal_id": 9, "action": "accept"})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        accept_proposal.assert_not_called()
        reject_proposal.assert_not_called()

    def test_json_proposal_action_invalid_proposal_id_returns_400_not_500(self):
        with _patch_patient_memory_access(), \
             patch.object(assistant_routes.patient_memory, "accept_proposal") as accept_proposal, \
             patch.object(assistant_routes.patient_memory, "reject_proposal") as reject_proposal:
            response = self.client.post("/api/patient-memory/proposal-action",
                                        json={"family_id": 1, "patient": "Саша", "proposal_id": "abc", "action": "accept"})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertNotEqual(response.status_code, 500)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        accept_proposal.assert_not_called()
        reject_proposal.assert_not_called()

    def test_json_proposal_action_missing_fields_return_structured_400(self):
        response = self.client.post("/api/patient-memory/proposal-action",
                                    json={"family_id": 1, "patient": "Саша"})
        _assert_json_400(response, "Не указаны обязательные поля")

    def test_json_proposal_action_unknown_action_returns_400_and_never_mutates(self):
        with _patch_patient_memory_access(), \
             patch.object(assistant_routes.patient_memory, "accept_proposal") as accept_proposal, \
             patch.object(assistant_routes.patient_memory, "reject_proposal") as reject_proposal:
            response = self.client.post("/api/patient-memory/proposal-action",
                                        json={"family_id": 1, "patient": "Саша", "proposal_id": 9, "action": "bogus"})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        self.assertEqual(response.json()["detail"], "Неизвестное действие")
        accept_proposal.assert_not_called()
        reject_proposal.assert_not_called()


class PatientMemorySharedPayloadParserTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(webapp.app, base_url="https://archive.example")
        self.original_overrides = dict(webapp.app.dependency_overrides)
        webapp.app.dependency_overrides[webapp.current_user] = lambda: 123

    def tearDown(self):
        webapp.app.dependency_overrides.clear()
        webapp.app.dependency_overrides.update(self.original_overrides)

    def test_form_and_json_content_types_both_exercise_shared_payload_parser(self):
        expected = (1, "Саша", "medication::morning", "correct", "2 раза в день", "мг", "после еды")
        with _patch_patient_memory_access(), patch.object(assistant_routes.patient_memory, "save_edit") as save_edit:
            html_form = self.client.post("/patient-memory/edit", data=_valid_edit_payload(), follow_redirects=False)
            html_json_body = self.client.post("/patient-memory/edit", json=_valid_edit_payload(), follow_redirects=False)
            json_json_body = self.client.post("/api/patient-memory/edit", json=_valid_edit_payload())
            json_form_body = self.client.post("/api/patient-memory/edit", data=_valid_edit_payload())
        self.assertEqual(html_form.status_code, 303, html_form.text)
        self.assertEqual(html_json_body.status_code, 303, html_json_body.text)
        self.assertEqual(json_json_body.status_code, 200, json_json_body.text)
        self.assertEqual(json_form_body.status_code, 200, json_form_body.text)
        self.assertEqual(save_edit.call_count, 4)
        save_edit.assert_has_calls([call(*expected)] * 4)

    def test_parser_rejects_malformed_json_and_non_dict_json_with_400(self):
        malformed = self.client.post("/api/patient-memory/edit", content="not json",
                                     headers={"content-type": "application/json"})
        non_dict = self.client.post("/api/patient-memory/edit", json=["a", "b"])
        missing = self.client.post("/api/patient-memory/manual-add", json={"family_id": 1, "patient": "Саша"})
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(non_dict.status_code, 400)
        self.assertEqual(missing.status_code, 400)
        self.assertTrue(malformed.headers["content-type"].startswith("application/json"))
        self.assertTrue(non_dict.headers["content-type"].startswith("application/json"))
        self.assertTrue(missing.headers["content-type"].startswith("application/json"))


if __name__ == "__main__":
    unittest.main()
