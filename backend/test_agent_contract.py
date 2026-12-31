"""The public agent contract: only add_to_tracker and update_status exist.

`apply` was removed from the skill and from the proposal allowlist. These tests
pin the backend to that contract, because the endpoint used to accept apply even
though every doc had stopped advertising it.
"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("API_KEY", "test-only")

from fastapi.testclient import TestClient

import api
import read_db

APP_KEY = {"X-API-Key": os.environ["API_KEY"]}
AGENT_KEY = {"Authorization": "Bearer st_test_key"}

SETTINGS_ON = {"enabled": True}


def client():
    return TestClient(api.app, raise_server_exceptions=False)


def identity(user_id="user-a"):
    return {"id": 1, "user_id": user_id}


class AgentToolAllowlistTests(unittest.TestCase):
    def test_only_tracker_actions_are_supported(self):
        self.assertEqual(read_db.AGENT_TOOLS, ("add_to_tracker", "update_status"))
        self.assertNotIn("apply", read_db.AGENT_TOOLS)
        self.assertIn("apply", read_db.AGENT_LEGACY_TOOLS)

    def test_policies_cannot_be_created_for_apply(self):
        response = client().post(
            "/agent/policies",
            json={"user_id": "user-a", "tool": "apply", "action": "allow"},
            headers=APP_KEY,
        )
        self.assertEqual(response.status_code, 400)


class AgentProposeTests(unittest.TestCase):
    def setUp(self):
        self.client = client()
        self.patches = [
            patch.object(read_db, "get_active_agent_key", return_value=identity()),
            patch.object(read_db, "touch_agent_key", return_value=None),
            patch.object(read_db, "touch_agent_health", return_value=None),
            patch.object(read_db, "get_agent_settings", return_value=SETTINGS_ON),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def post(self, payload):
        return self.client.post("/agent/propose", json=payload, headers=AGENT_KEY)

    def test_apply_is_rejected(self):
        response = self.post({
            "tool": "apply",
            "payload": {"company": "Acme", "role": "SWE Intern", "link": "https://example.com/job"},
        })
        self.assertEqual(response.status_code, 410)
        self.assertIn("not an agent action", response.json()["detail"])

    def test_unknown_tool_is_rejected(self):
        response = self.post({"tool": "delete_everything", "payload": {"company": "A", "role": "B"}})
        self.assertEqual(response.status_code, 400)

    def test_malformed_payload_is_rejected(self):
        response = self.post({"tool": "add_to_tracker", "payload": {"company": "Acme"}})
        self.assertEqual(response.status_code, 400)

    def test_status_outside_the_tracker_columns_is_rejected(self):
        response = self.post({
            "tool": "update_status",
            "payload": {"company": "Acme", "role": "SWE Intern", "status": "Hired"},
        })
        self.assertEqual(response.status_code, 400)

    def test_expanded_tracker_statuses_are_accepted(self):
        for status in ("OA", "Ghosted", "Withdrawn"):
            with patch.object(read_db, "evaluate_agent_proposal", return_value=("ask", None)), patch.object(
                read_db, "create_agent_proposal", return_value=42
            ):
                response = self.post({
                    "tool": "update_status",
                    "payload": {"company": "Acme", "role": "SWE Intern", "status": status},
                })
            self.assertEqual(response.status_code, 200, status)

    def test_disabled_agent_is_rejected(self):
        with patch.object(read_db, "get_agent_settings", return_value={"enabled": False}):
            response = self.post({
                "tool": "add_to_tracker",
                "payload": {"company": "Acme", "role": "SWE Intern"},
            })
        self.assertEqual(response.status_code, 403)

    def test_blocked_policy_is_rejected(self):
        with patch.object(read_db, "evaluate_agent_proposal", return_value=("block", {"id": 1})):
            response = self.post({
                "tool": "add_to_tracker",
                "payload": {"company": "Acme", "role": "SWE Intern"},
            })
        self.assertEqual(response.status_code, 403)

    def test_allowed_action_is_queued_as_pending_by_default(self):
        with patch.object(read_db, "evaluate_agent_proposal", return_value=("ask", None)), patch.object(
            read_db, "create_agent_proposal", return_value=42
        ) as create:
            response = self.post({
                "tool": "add_to_tracker",
                "payload": {"company": "Acme", "role": "SWE Intern", "link": "https://example.com/j"},
            })
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["proposal_id"], 42)
        self.assertEqual(body["status"], "pending")
        create.assert_called_once()

    def test_unknown_agent_key_is_rejected(self):
        with patch.object(read_db, "get_active_agent_key", return_value=None):
            response = self.post({"tool": "add_to_tracker", "payload": {"company": "A", "role": "B"}})
        self.assertEqual(response.status_code, 401)


class AgentDecisionTests(unittest.TestCase):
    def setUp(self):
        self.client = client()
        p = patch.object(api, "enforce_signin", return_value=None)
        p.start()
        self.addCleanup(p.stop)

    def decide(self, proposal, decision="approved", user_id="user-a"):
        proposal_id = (proposal or {}).get("id", 7)
        with patch.object(read_db, "get_agent_proposal", return_value=proposal):
            return self.client.post(
                f"/agent/proposals/{proposal_id}/decision",
                json={"user_id": user_id, "decision": decision},
                headers=APP_KEY,
            )

    def proposal(self, tool="add_to_tracker", user_id="user-a", status="pending"):
        return {
            "id": 7,
            "user_id": user_id,
            "tool": tool,
            "payload": {"company": "Acme", "role": "SWE Intern"},
            "status": status,
        }

    def test_supported_pending_proposal_can_be_approved(self):
        with patch.object(read_db, "decide_agent_proposal", return_value=True) as decide:
            response = self.decide(self.proposal())
        self.assertEqual(response.status_code, 200)
        decide.assert_called_once_with(7, "approved")

    def test_legacy_apply_proposal_cannot_be_approved(self):
        with patch.object(read_db, "decide_agent_proposal", return_value=True) as decide:
            response = self.decide(self.proposal(tool="apply"))
        self.assertEqual(response.status_code, 409)
        decide.assert_not_called()

    def test_legacy_apply_proposal_cannot_be_rejected_into_execution_either(self):
        with patch.object(read_db, "decide_agent_proposal", return_value=True) as decide:
            response = self.decide(self.proposal(tool="apply"), decision="rejected")
        self.assertEqual(response.status_code, 409)
        decide.assert_not_called()

    def test_legacy_apply_proposal_can_be_dismissed(self):
        with patch.object(read_db, "decide_agent_proposal", return_value=True) as decide:
            response = self.decide(self.proposal(tool="apply"), decision="cancelled")
        self.assertEqual(response.status_code, 200)
        decide.assert_called_once_with(7, "cancelled")

    def test_another_users_proposal_is_forbidden(self):
        with patch.object(read_db, "decide_agent_proposal", return_value=True) as decide:
            response = self.decide(self.proposal(user_id="user-b"), user_id="user-a")
        self.assertEqual(response.status_code, 403)
        decide.assert_not_called()

    def test_already_decided_proposal_conflicts(self):
        response = self.decide(self.proposal(status="approved"))
        self.assertEqual(response.status_code, 409)

    def test_missing_proposal_is_not_found(self):
        response = self.decide(None)
        self.assertEqual(response.status_code, 404)

    def test_apply_answer_route_is_gone(self):
        response = self.client.post(
            "/agent/proposals/7/answer",
            json={"user_id": "user-a", "answers": {"school": "NYU"}},
            headers=APP_KEY,
        )
        self.assertIn(response.status_code, (404, 405))


class AgentReadAuthorizationTests(unittest.TestCase):
    """The app key ships in the public frontend bundle.

    It authenticates the app, not a user, so /agent/* reads must also prove the
    session that the user_id belongs to. Before this test, passing any user_id
    with the bundle key returned that account's proposals, settings and policies.
    """

    def setUp(self):
        api._SIGNIN_CACHE.clear()
        self.addCleanup(api._SIGNIN_CACHE.clear)
        # enforce_signin only builds its URL when Supabase is configured, which
        # these tests patch on/off per case.
        for attr, value in (("SUPABASE_URL", "http://supabase.test"),
                            ("SUPABASE_SERVICE_ROLE_KEY", "test-service")):
            p = patch.object(api, attr, value)
            p.start()
            self.addCleanup(p.stop)

    def request(self, headers):
        from starlette.requests import Request
        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/agent/proposals",
            "raw_path": b"/agent/proposals",
            "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
        }
        return Request(scope)

    def fake_gotrue(self, user_id):
        class Resp:
            status_code = 200

            def json(self):
                return {"id": user_id, "email": f"{user_id}@example.com"}

        return patch.object(api.requests, "get", return_value=Resp())

    def test_app_key_without_session_is_rejected(self):
        with patch.object(read_db, "get_active_agent_key", return_value=None), patch.object(
            api, "_supabase_configured", return_value=True
        ):
            from fastapi import HTTPException
            with self.assertRaises(HTTPException) as ctx:
                api.resolve_actor(self.request({"X-API-Key": os.environ["API_KEY"]}), "user-a")
        self.assertEqual(ctx.exception.status_code, 401)

    def test_session_for_another_user_is_forbidden(self):
        with patch.object(read_db, "get_active_agent_key", return_value=None), patch.object(
            api, "_supabase_configured", return_value=True
        ), self.fake_gotrue("user-b"):
            from fastapi import HTTPException
            with self.assertRaises(HTTPException) as ctx:
                api.resolve_actor(
                    self.request({"X-API-Key": os.environ["API_KEY"], "X-Supabase-Token": "tok-b"}),
                    "user-a",
                )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_matching_session_resolves_the_user(self):
        with patch.object(read_db, "get_active_agent_key", return_value=None), patch.object(
            api, "_supabase_configured", return_value=True
        ), self.fake_gotrue("user-a"):
            actor = api.resolve_actor(
                self.request({"X-API-Key": os.environ["API_KEY"], "X-Supabase-Token": "tok-a"}),
                "user-a",
            )
        self.assertEqual(actor, "user-a")

    def test_personal_agent_key_needs_no_session(self):
        with patch.object(read_db, "get_active_agent_key", return_value=identity("user-a")), patch.object(
            read_db, "touch_agent_key", return_value=None
        ), patch.object(read_db, "touch_agent_health", return_value=None), patch.object(
            api, "_supabase_configured", return_value=True
        ):
            actor = api.resolve_actor(self.request({"Authorization": "Bearer st_test_key"}), "")
        self.assertEqual(actor, "user-a")

    def test_local_mode_without_supabase_stays_open(self):
        with patch.object(read_db, "get_active_agent_key", return_value=None), patch.object(
            api, "_supabase_configured", return_value=False
        ):
            actor = api.resolve_actor(self.request({"X-API-Key": os.environ["API_KEY"]}), "user-a")
        self.assertEqual(actor, "user-a")


if __name__ == "__main__":
    unittest.main()
