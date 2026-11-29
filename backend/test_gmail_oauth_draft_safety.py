import os
import re
import json
import uuid
import base64
import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import patch, AsyncMock, MagicMock
from urllib.parse import urlparse, parse_qs
from fastapi.testclient import TestClient

from backend.main import app
from backend.database import get_db, init_db
from backend.google_service import (
    GOOGLE_SCOPES,
    get_google_auth_url,
    create_gmail_draft,
    is_gmail_scope_missing_error,
    GoogleAuthRequiredError,
    GmailScopeMissingError,
    GmailPermissionDeniedError,
    GmailApiRejectionError,
    GmailNetworkError,
    UncertainDraftOutcomeError,
    reconcile_gmail_draft,
    ReconciliationIndeterminateError,
    ReconciliationNetworkError,
    ReconciliationApiError,
    ReconciliationIncompleteError,
)
from backend.agent import query_llm_planner, execute_policy_gate_and_tools
from backend.orchestrator import execute_daily_run


class TestGmailOAuthAndDraftSafety(unittest.TestCase):
    def setUp(self):
        init_db()
        self.client = TestClient(app)
        self.user_id = f"test_safety_user_{uuid.uuid4().hex[:8]}"
        self.session_id = f"sess_{uuid.uuid4().hex}"
        conn = get_db()
        conn.execute("DELETE FROM user_approvals WHERE user_id = ?", (self.user_id,))
        conn.execute("DELETE FROM user_activity WHERE user_id = ?", (self.user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (self.user_id,))
        conn.execute(
            "INSERT INTO users (id, email, name, created_at) VALUES (?, ?, ?, ?)",
            (self.user_id, "safety_user@example.com", "Safety User", "2026-01-01T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO sessions (session_id, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
            (self.session_id, self.user_id, "2099-01-01T00:00:00Z", datetime.now(timezone.utc).isoformat())
        )
        conn.commit()
        conn.close()
        self.client.cookies.set("session_id", self.session_id)

    def tearDown(self):
        conn = get_db()
        conn.execute("DELETE FROM user_approvals WHERE user_id = ?", (self.user_id,))
        conn.execute("DELETE FROM user_activity WHERE user_id = ?", (self.user_id,))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (self.user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (self.user_id,))
        conn.commit()
        conn.close()

    # ---------------------------------------------------------
    # Bug 1: OAuth permissions & Privacy Disclosures Alignment
    # ---------------------------------------------------------
    def test_google_scopes_include_readonly_and_compose(self):
        """Verify GOOGLE_SCOPES contains both gmail.readonly and gmail.compose."""
        self.assertIn("https://www.googleapis.com/auth/gmail.readonly", GOOGLE_SCOPES)
        self.assertIn("https://www.googleapis.com/auth/gmail.compose", GOOGLE_SCOPES)

    def test_get_google_auth_url_contains_all_scopes_and_consent(self):
        """Verify get_google_auth_url includes consent prompt and both scopes."""
        with patch("backend.google_service.GOOGLE_CLIENT_ID", "dummy_client_id"):
            url = get_google_auth_url("state_123")
        parsed = urlparse(url)
        params = parse_qs(parsed.query)
        self.assertEqual(params.get("prompt"), ["consent"])
        scopes = params.get("scope", [""])[0].split()
        self.assertIn("https://www.googleapis.com/auth/gmail.readonly", scopes)
        self.assertIn("https://www.googleapis.com/auth/gmail.compose", scopes)

    def test_privacy_and_login_disclosures_truthful(self):
        """Verify frontend disclosures truthfully disclose gmail.compose and no autonomous send/delete."""
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        
        # Check LoginView.jsx
        login_path = os.path.join(repo_dir, "src", "views", "LoginView.jsx")
        with open(login_path, "r", encoding="utf-8") as f:
            login_src = f.read()
        self.assertNotIn("No send, delete, or compose permission requested", login_src)
        self.assertIn("gmail.compose", login_src)
        self.assertIn("gmail.readonly", login_src)
        self.assertIn("No send or delete permission", login_src)

        # Check PrivacyView.jsx
        privacy_path = os.path.join(repo_dir, "src", "views", "PrivacyView.jsx")
        with open(privacy_path, "r", encoding="utf-8") as f:
            privacy_src = f.read()
        self.assertIn("https://www.googleapis.com/auth/gmail.compose", privacy_src)
        self.assertIn("https://www.googleapis.com/auth/gmail.readonly", privacy_src)
        self.assertIn("gmail.compose", privacy_src)

        # Check TermsView.jsx
        terms_path = os.path.join(repo_dir, "src", "views", "TermsView.jsx")
        with open(terms_path, "r", encoding="utf-8") as f:
            terms_src = f.read()
        self.assertIn("Supervised Email Task Proposals", terms_src)
        self.assertIn("Drafts", terms_src)

    # ---------------------------------------------------------
    # Bug 2: Missing Compose Permission Error & Reauth Flow
    # ---------------------------------------------------------
    def test_is_gmail_scope_missing_error_payload_inspection(self):
        """Verify is_gmail_scope_missing_error reliably identifies genuine scope failures."""
        # 1. Google RPC detail with ACCESS_TOKEN_SCOPE_INSUFFICIENT
        resp_rpc = MagicMock()
        resp_rpc.status_code = 403
        resp_rpc.json.return_value = {
            "error": {
                "code": 403,
                "message": "Request had insufficient authentication scopes.",
                "status": "PERMISSION_DENIED",
                "details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]
            }
        }
        self.assertTrue(is_gmail_scope_missing_error(resp_rpc))

        # 2. Google API v1 errors list with insufficientPermissions
        resp_v1 = MagicMock()
        resp_v1.status_code = 403
        resp_v1.json.return_value = {
            "error": {
                "code": 403,
                "errors": [{"reason": "insufficientPermissions", "message": "Insufficient Permission"}]
            }
        }
        self.assertTrue(is_gmail_scope_missing_error(resp_v1))

        # 3. Non-scope 403: User disabled / domain policy
        resp_policy = MagicMock()
        resp_policy.status_code = 403
        resp_policy.json.return_value = {
            "error": {
                "code": 403,
                "message": "User account restricted by domain administrator.",
                "details": [{"reason": "USER_DISABLED"}]
            }
        }
        self.assertFalse(is_gmail_scope_missing_error(resp_policy))

        # 4. Non-scope 403: Rate limit / quota
        resp_quota = MagicMock()
        resp_quota.status_code = 403
        resp_quota.json.return_value = {
            "error": {
                "code": 403,
                "message": "Daily user sending quota exceeded.",
                "errors": [{"reason": "dailyLimitExceeded"}]
            }
        }
        self.assertFalse(is_gmail_scope_missing_error(resp_quota))

        # 5. Non-scope 403: Generic permission wording that must NOT be confused with OAuth scopes
        resp_generic = MagicMock()
        resp_generic.status_code = 403
        resp_generic.json.return_value = {
            "error": {
                "code": 403,
                "message": "User has insufficient permission to access this shared mailbox under domain rules."
            }
        }
        self.assertFalse(is_gmail_scope_missing_error(resp_generic))

    def test_create_gmail_draft_detects_genuine_scope_missing(self):
        """Verify genuine 403 insufficient scope raises GmailScopeMissingError."""
        fake_response = MagicMock()
        fake_response.status_code = 403
        fake_response.json.return_value = {
            "error": {
                "code": 403,
                "message": "Request had insufficient authentication scopes.",
                "details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]
            }
        }

        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="valid_tok")), \
             patch("backend.google_service._client_post", new=AsyncMock(return_value=fake_response)):
            with self.assertRaises(GmailScopeMissingError):
                asyncio.run(create_gmail_draft(self.user_id, "to@example.com", "Sub", "Body"))

    def test_create_gmail_draft_detects_non_scope_403(self):
        """Verify unrelated 403 response raises GmailPermissionDeniedError, NOT GmailScopeMissingError."""
        fake_response = MagicMock()
        fake_response.status_code = 403
        fake_response.json.return_value = {
            "error": {
                "code": 403,
                "message": "The user is prohibited from creating drafts by organizational policy.",
                "details": [{"reason": "USER_DISABLED_OR_POLICY_VIOLATION"}]
            }
        }

        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="valid_tok")), \
             patch("backend.google_service._client_post", new=AsyncMock(return_value=fake_response)):
            with self.assertRaises(GmailPermissionDeniedError):
                asyncio.run(create_gmail_draft(self.user_id, "to@example.com", "Sub", "Body"))

    def test_create_gmail_draft_detects_missing_access_token(self):
        """Verify missing/expired token raises GoogleAuthRequiredError."""
        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value=None)):
            with self.assertRaises(GoogleAuthRequiredError):
                asyncio.run(create_gmail_draft(self.user_id, "to@example.com", "Sub", "Body"))

    def test_create_gmail_draft_detects_401_unauthorized(self):
        """Verify HTTP 401 from Gmail API raises GoogleAuthRequiredError."""
        fake_response = MagicMock()
        fake_response.status_code = 401
        fake_response.json.return_value = {"error": {"code": 401, "message": "Invalid Credentials"}}

        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="valid_tok")), \
             patch("backend.google_service._client_post", new=AsyncMock(return_value=fake_response)):
            with self.assertRaises(GoogleAuthRequiredError):
                asyncio.run(create_gmail_draft(self.user_id, "to@example.com", "Sub", "Body"))

    def test_create_gmail_draft_detects_network_error(self):
        """Verify network/timeout error raises GmailNetworkError."""
        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="valid_tok")), \
             patch("backend.google_service._client_post", new=AsyncMock(side_effect=Exception("Connection timed out"))):
            with self.assertRaises(GmailNetworkError):
                asyncio.run(create_gmail_draft(self.user_id, "to@example.com", "Sub", "Body"))

    def test_approval_action_reverts_to_pending_on_missing_scope(self):
        """Verify missing compose scope resets status to pending and returns 403 with reauth_required."""
        approval_id = f"appr_test_scope_err_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, created_at)
            VALUES (?, ?, 'Email Draft', ?, ?, ?, 'Medium', ?, 'pending', '2026-01-01T00:00:00Z')
        """, (approval_id, self.user_id, "colleague@company.com", "Meeting Followup", "Draft reply", "Hello, following up."))
        conn.commit()
        conn.close()

        with patch("backend.google_service.create_gmail_draft", new=AsyncMock(side_effect=GmailScopeMissingError("Scope missing"))):
            resp = self.client.post(f"/api/user/approvals/{approval_id}/action", json={"action": "approve"})

        self.assertEqual(resp.status_code, 403)
        data = resp.json()
        detail = data.get("detail", {})
        self.assertEqual(detail.get("code"), "MISSING_COMPOSE_SCOPE")
        self.assertTrue(detail.get("reauth_required"))

        # Verify DB: status must be pending, gmail_draft_id must be None
        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (approval_id,)).fetchone()
        conn.close()
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["gmail_draft_id"])

    def test_approval_action_non_scope_403_returns_permission_denied(self):
        """Verify non-scope 403 resets status to pending, returns GMAIL_PERMISSION_DENIED and reauth_required=False."""
        approval_id = f"appr_test_perm_denied_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, created_at)
            VALUES (?, ?, 'Email Draft', ?, ?, ?, 'Medium', ?, 'pending', '2026-01-01T00:00:00Z')
        """, (approval_id, self.user_id, "colleague@company.com", "Meeting Followup", "Draft reply", "Hello, following up."))
        conn.commit()
        conn.close()

        with patch("backend.google_service.create_gmail_draft", new=AsyncMock(side_effect=GmailPermissionDeniedError("Domain policy restricted"))):
            resp = self.client.post(f"/api/user/approvals/{approval_id}/action", json={"action": "approve"})

        self.assertEqual(resp.status_code, 403)
        data = resp.json()
        detail = data.get("detail", {})
        self.assertEqual(detail.get("code"), "GMAIL_PERMISSION_DENIED")
        self.assertFalse(detail.get("reauth_required"))

        # Verify DB: status must be pending, gmail_draft_id must be None
        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (approval_id,)).fetchone()
        conn.close()
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["gmail_draft_id"])

    def test_approval_action_auth_required_returns_401(self):
        """Verify disconnected/expired token resets status to pending, returns 401 with GOOGLE_AUTH_REQUIRED."""
        approval_id = f"appr_test_auth_req_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, created_at)
            VALUES (?, ?, 'Email Draft', ?, ?, ?, 'Medium', ?, 'pending', '2026-01-01T00:00:00Z')
        """, (approval_id, self.user_id, "colleague@company.com", "Meeting Followup", "Draft reply", "Hello, following up."))
        conn.commit()
        conn.close()

        with patch("backend.google_service.create_gmail_draft", new=AsyncMock(side_effect=GoogleAuthRequiredError("Token expired"))):
            resp = self.client.post(f"/api/user/approvals/{approval_id}/action", json={"action": "approve"})

        self.assertEqual(resp.status_code, 401)
        data = resp.json()
        detail = data.get("detail", {})
        self.assertEqual(detail.get("code"), "GOOGLE_AUTH_REQUIRED")
        self.assertTrue(detail.get("reauth_required"))

        # Verify DB: status must be pending, gmail_draft_id must be None
        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (approval_id,)).fetchone()
        conn.close()
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["gmail_draft_id"])

    def test_approval_retry_after_granting_scope_succeeds(self):
        """Verify after missing scope error, granting scope and retrying succeeds."""
        approval_id = f"appr_test_scope_retry_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, created_at)
            VALUES (?, ?, 'Email Draft', ?, ?, ?, 'Medium', ?, 'pending', '2026-01-01T00:00:00Z')
        """, (approval_id, self.user_id, "colleague@company.com", "Meeting Followup", "Draft reply", "Hello, following up."))
        conn.commit()
        conn.close()

        # 1. First attempt fails with missing scope
        with patch("backend.google_service.create_gmail_draft", new=AsyncMock(side_effect=GmailScopeMissingError("Scope missing"))):
            resp1 = self.client.post(f"/api/user/approvals/{approval_id}/action", json={"action": "approve"})
        self.assertEqual(resp1.status_code, 403)

        # 2. Second attempt succeeds (simulating reauthorization)
        with patch("backend.google_service.create_gmail_draft", new=AsyncMock(return_value="draft_id_success_999")):
            resp2 = self.client.post(f"/api/user/approvals/{approval_id}/action", json={"action": "approve"})
        self.assertEqual(resp2.status_code, 200)
        data = resp2.json()
        self.assertEqual(data.get("status"), "approved")
        self.assertEqual(data.get("gmail_draft_id"), "draft_id_success_999")

        # Verify DB state
        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (approval_id,)).fetchone()
        conn.close()
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["gmail_draft_id"], "draft_id_success_999")

    def test_approval_action_confirmed_api_rejection_reverts_to_pending(self):
        """Verify confirmed API rejection (e.g. 400 Bad Request) safely restores pending and clears creating state."""
        approval_id = f"appr_test_api_rej_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, created_at)
            VALUES (?, ?, 'Email Draft', ?, ?, ?, 'Medium', ?, 'pending', '2026-01-01T00:00:00Z')
        """, (approval_id, self.user_id, "colleague@company.com", "Subject", "Reason", "Draft body"))
        conn.commit()
        conn.close()

        with patch("backend.google_service.create_gmail_draft", new=AsyncMock(side_effect=GmailApiRejectionError("Gmail draft creation failed (400)."))):
            resp = self.client.post(f"/api/user/approvals/{approval_id}/action", json={"action": "approve"})

        self.assertEqual(resp.status_code, 502)
        self.assertIn("rejected by API", resp.json().get("detail", ""))

        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (approval_id,)).fetchone()
        conn.close()
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["gmail_draft_id"])

    def test_approval_action_uncertain_outcome_preserves_creating_state(self):
        """Verify typed UncertainDraftOutcomeError keeps status='approved' and gmail_draft_id='creating' to block duplicate blind retries."""
        approval_id = f"appr_test_uncert_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, created_at)
            VALUES (?, ?, 'Email Draft', ?, ?, ?, 'Medium', ?, 'pending', '2026-01-01T00:00:00Z')
        """, (approval_id, self.user_id, "colleague@company.com", "Subject", "Reason", "Draft body"))
        conn.commit()
        conn.close()

        with patch("backend.google_service.create_gmail_draft", new=AsyncMock(side_effect=UncertainDraftOutcomeError("No draft ID returned"))):
            resp = self.client.post(f"/api/user/approvals/{approval_id}/action", json={"action": "approve"})

        self.assertEqual(resp.status_code, 502)
        self.assertIn("outcome uncertain", resp.json().get("detail", ""))

        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (approval_id,)).fetchone()
        conn.close()
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["gmail_draft_id"], "creating")

    def test_approval_action_generic_unexpected_exception_preserves_creating_state(self):
        """Verify generic unexpected exception after dispatch keeps status='approved' and gmail_draft_id='creating'."""
        approval_id = f"appr_test_unexpect_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, created_at)
            VALUES (?, ?, 'Email Draft', ?, ?, ?, 'Medium', ?, 'pending', '2026-01-01T00:00:00Z')
        """, (approval_id, self.user_id, "colleague@company.com", "Subject", "Reason", "Draft body"))
        conn.commit()
        conn.close()

        with patch("backend.google_service.create_gmail_draft", new=AsyncMock(side_effect=RuntimeError("Unexpected connection drop post-send"))):
            resp = self.client.post(f"/api/user/approvals/{approval_id}/action", json={"action": "approve"})

        self.assertEqual(resp.status_code, 502)
        self.assertIn("outcome uncertain", resp.json().get("detail", ""))

        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (approval_id,)).fetchone()
        conn.close()
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["gmail_draft_id"], "creating")

    # ---------------------------------------------------------
    # Bug 3: Safe AI Fallback & Recipient Validation
    # ---------------------------------------------------------
    def test_deterministic_router_refuses_draft_when_no_ai_key(self):
        """When AI API key is missing and user asks to draft email, refuse instead of staging fake draft."""
        context = {
            "user": {"id": self.user_id, "name": "Safety User"},
            "workspace": {"id": "General", "name": "General"},
            "tasks": [],
            "calendar_events": [],
            "notes": []
        }
        with patch.dict(os.environ, {"GEMINI_API_KEY": "", "OPENAI_API_KEY": ""}, clear=False):
            reply = asyncio.run(query_llm_planner("draft reply to collaborator", context))

        # Must not be a JSON action staging a fake draft
        self.assertNotIn("collaborator@organization.org", reply)
        self.assertIn("AI Draft Reply Unavailable", reply)

    def test_policy_gate_rejects_placeholder_and_invalid_recipients(self):
        """Verify propose_draft refuses placeholder, fabricated, or invalid email targets."""
        invalid_targets = [
            "collaborator@organization.org",
            "recipient@domain.com",
            "sender@domain.com",
            "user@example.com",
            "not-an-email",
            "",
            "   ",
        ]
        for bad_target in invalid_targets:
            chat_json = json.dumps({
                "response": "Drafting",
                "action": {
                    "tool": "propose_draft",
                    "parameters": {
                        "target": bad_target,
                        "subject": "Valid Subject",
                        "draft_content": "Valid content for draft"
                    }
                }
            })
            res = asyncio.run(execute_policy_gate_and_tools(chat_json, self.user_id, None, False))
            self.assertIn("Refused", res.get("policy_decision", ""))
            self.assertFalse(res.get("approval_required", False))

        # Check DB: no approvals staged
        conn = get_db()
        approvals = conn.execute("SELECT * FROM user_approvals WHERE user_id = ?", (self.user_id,)).fetchall()
        conn.close()
        self.assertEqual(len(approvals), 0)

    def test_policy_gate_rejects_empty_or_placeholder_content(self):
        """Verify propose_draft refuses empty or default placeholder content."""
        bad_contents = ["", "   ", "Draft content", "draft content"]
        for bad_content in bad_contents:
            chat_json = json.dumps({
                "response": "Drafting",
                "action": {
                    "tool": "propose_draft",
                    "parameters": {
                        "target": "real_partner@enterprise.org",
                        "subject": "Valid Subject",
                        "draft_content": bad_content
                    }
                }
            })
            res = asyncio.run(execute_policy_gate_and_tools(chat_json, self.user_id, None, False))
            self.assertIn("Refused", res.get("policy_decision", ""))

        conn = get_db()
        approvals = conn.execute("SELECT * FROM user_approvals WHERE user_id = ?", (self.user_id,)).fetchall()
        conn.close()
        self.assertEqual(len(approvals), 0)

    def test_policy_gate_accepts_valid_email_and_content(self):
        """Verify propose_draft stages approval when recipient and content are valid."""
        chat_json = json.dumps({
            "response": "Drafting valid email",
            "action": {
                "tool": "propose_draft",
                "parameters": {
                    "target": "real_partner@enterprise.org",
                    "subject": "Q3 Planning Call",
                    "draft_content": "Hi Team,\n\nLet us schedule the Q3 planning call for Thursday.\n\nBest,\nSafety User"
                }
            }
        })
        res = asyncio.run(execute_policy_gate_and_tools(chat_json, self.user_id, None, False))
        self.assertTrue(res.get("approval_required"))
        appr_id = res.get("approval_id")

        conn = get_db()
        row = conn.execute("SELECT * FROM user_approvals WHERE id = ?", (appr_id,)).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row["target"], "real_partner@enterprise.org")
        self.assertEqual(row["subject"], "Q3 Planning Call")
        self.assertEqual(row["status"], "pending")

    def test_daily_run_rejects_placeholder_sender_email(self):
        """Verify execute_daily_run never stages an approval with sender@domain.com or missing email."""
        mock_messages = [{
            "id": "msg_fake_1",
            "subject": "Project sync meeting",
            "snippet": "Please reply with your availability.",
            "senderName": "Some Collaborator",
            "senderEmail": "sender@domain.com",  # Placeholder
        }]

        with patch("backend.orchestrator.fetch_gmail_messages", new=AsyncMock(return_value={"messages": mock_messages})):
            result = asyncio.run(execute_daily_run(self.user_id, trigger_type="manual"))

        conn = get_db()
        approvals = conn.execute("SELECT * FROM user_approvals WHERE user_id = ?", (self.user_id,)).fetchall()
        conn.close()
        self.assertEqual(len(approvals), 0)

    # ---------------------------------------------------------
    # Reconciliation Safety & Indeterminate State Tests
    # ---------------------------------------------------------
    def test_reconcile_gmail_draft_match_found_and_adopted(self):
        """Verify reconcile_gmail_draft returns draft ID when marker and content match, and endpoint adopts it."""
        import base64
        appr_id = f"appr_rec_match_{uuid.uuid4().hex[:6]}"
        expected_to = "partner@enterprise.com"
        expected_subject = "Quarterly Business Review"
        expected_body = "Looking forward to our discussion."

        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', ?, ?, 'Discussion', 'Medium', ?, 'approved', 'creating', '2026-01-01T00:00:00Z')
        """, (appr_id, self.user_id, expected_to, expected_subject, expected_body))
        conn.commit()
        conn.close()

        list_resp = MagicMock(status_code=200)
        list_resp.json.return_value = {"drafts": [{"id": "draft_matched_101"}]}

        raw_b64 = base64.urlsafe_b64encode(expected_body.encode("utf-8")).decode("ascii")
        det_resp = MagicMock(status_code=200)
        det_resp.json.return_value = {
            "id": "draft_matched_101",
            "message": {
                "payload": {
                    "headers": [
                        {"name": "X-Assistant-Approval-Id", "value": appr_id},
                        {"name": "To", "value": expected_to},
                        {"name": "Subject", "value": expected_subject},
                    ],
                    "body": {"data": raw_b64}
                }
            }
        }

        # Test direct reconcile_gmail_draft function
        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="mock_token")), \
             patch("backend.google_service._client_get", new=AsyncMock(side_effect=[list_resp, det_resp])):
            reconciled = asyncio.run(reconcile_gmail_draft(
                self.user_id,
                appr_id,
                expected_to=expected_to,
                expected_subject=expected_subject,
                expected_body=expected_body
            ))
        self.assertEqual(reconciled, "draft_matched_101")

        # Test endpoint adoption on retry
        with patch("backend.google_service.reconcile_gmail_draft", new=AsyncMock(return_value="draft_matched_101")):
            resp = self.client.post(f"/api/user/approvals/{appr_id}/action", json={"action": "approve"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json().get("gmail_draft_id"), "draft_matched_101")

        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (appr_id,)).fetchone()
        conn.close()
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["gmail_draft_id"], "draft_matched_101")

    def test_reconcile_gmail_draft_completed_search_confirmed_absence(self):
        """Verify completed search confirms absence (returns None) without crashing or creating duplicates."""
        appr_id = f"appr_rec_absent_{uuid.uuid4().hex[:6]}"
        list_resp = MagicMock(status_code=200)
        list_resp.json.return_value = {"drafts": []}  # Exhaustive search: 0 drafts

        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="mock_token")), \
             patch("backend.google_service._client_get", new=AsyncMock(return_value=list_resp)):
            reconciled = asyncio.run(reconcile_gmail_draft(
                self.user_id,
                appr_id,
                expected_to="to@example.com",
                expected_subject="Subj",
                expected_body="Body"
            ))
        self.assertIsNone(reconciled)

    def test_reconcile_gmail_draft_list_network_failure(self):
        """Verify network failure during drafts listing raises ReconciliationNetworkError and does not leak token."""
        secret_token = "ya29.super_secret_sensitive_token"
        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value=secret_token)), \
             patch("backend.google_service._client_get", new=AsyncMock(side_effect=Exception(f"Connection timeout with token {secret_token}"))):
            with self.assertRaises(ReconciliationNetworkError) as ctx:
                asyncio.run(reconcile_gmail_draft(
                    self.user_id,
                    "appr_net_fail",
                    expected_to="to@example.com",
                    expected_subject="Subj",
                    expected_body="Body"
                ))
            self.assertNotIn(secret_token, str(ctx.exception))

    def test_reconcile_gmail_draft_list_http_failure(self):
        """Verify HTTP 500, 401, and 403 during drafts listing raise appropriate typed exceptions."""
        # 1. 500 Server Error -> ReconciliationApiError
        resp_500 = MagicMock(status_code=500, text="Internal Server Error")
        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="mock_token")), \
             patch("backend.google_service._client_get", new=AsyncMock(return_value=resp_500)):
            with self.assertRaises(ReconciliationApiError) as ctx:
                asyncio.run(reconcile_gmail_draft(self.user_id, "appr_http_500"))
            self.assertEqual(ctx.exception.status_code, 500)

        # 2. 401 Unauthorized -> GoogleAuthRequiredError
        resp_401 = MagicMock(status_code=401, text="Unauthorized")
        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="mock_token")), \
             patch("backend.google_service._client_get", new=AsyncMock(return_value=resp_401)):
            with self.assertRaises(GoogleAuthRequiredError):
                asyncio.run(reconcile_gmail_draft(self.user_id, "appr_http_401"))

        # 3. 403 Forbidden with missing scope -> GmailScopeMissingError
        resp_403_scope = MagicMock(status_code=403, text='{"error": {"details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]}}')
        resp_403_scope.json.return_value = {"error": {"details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]}}
        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="mock_token")), \
             patch("backend.google_service._client_get", new=AsyncMock(return_value=resp_403_scope)):
            with self.assertRaises(GmailScopeMissingError):
                asyncio.run(reconcile_gmail_draft(self.user_id, "appr_http_403_scope"))

    def test_reconcile_gmail_draft_pagination_matching_draft_on_later_page(self):
        """Verify pagination correctly requests next page and finds matching draft on page 2."""
        import base64
        appr_id = f"appr_rec_page2_{uuid.uuid4().hex[:6]}"
        expected_to = "page2@partner.org"
        expected_subject = "Page 2 Subject"
        expected_body = "Draft body on second page."

        # Page 1: returns draft_p1 without match, and nextPageToken="token_page_2"
        page1_list = MagicMock(status_code=200)
        page1_list.json.return_value = {
            "drafts": [{"id": "draft_p1"}],
            "nextPageToken": "token_page_2"
        }
        page1_det = MagicMock(status_code=200)
        page1_det.json.return_value = {
            "id": "draft_p1",
            "message": {
                "payload": {
                    "headers": [{"name": "X-Assistant-Approval-Id", "value": "different_appr"}],
                    "body": {"data": ""}
                }
            }
        }

        # Page 2: returns draft_p2 with exact match, no nextPageToken
        page2_list = MagicMock(status_code=200)
        page2_list.json.return_value = {
            "drafts": [{"id": "draft_p2_match"}],
        }
        raw_b64 = base64.urlsafe_b64encode(expected_body.encode("utf-8")).decode("ascii")
        page2_det = MagicMock(status_code=200)
        page2_det.json.return_value = {
            "id": "draft_p2_match",
            "message": {
                "payload": {
                    "headers": [
                        {"name": "X-Assistant-Approval-Id", "value": appr_id},
                        {"name": "To", "value": expected_to},
                        {"name": "Subject", "value": expected_subject},
                    ],
                    "body": {"data": raw_b64}
                }
            }
        }

        mock_client_get = AsyncMock(side_effect=[page1_list, page1_det, page2_list, page2_det])

        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="mock_token")), \
             patch("backend.google_service._client_get", new=mock_client_get):
            reconciled = asyncio.run(reconcile_gmail_draft(
                self.user_id,
                appr_id,
                expected_to=expected_to,
                expected_subject=expected_subject,
                expected_body=expected_body,
                max_pages=5
            ))

        self.assertEqual(reconciled, "draft_p2_match")
        self.assertEqual(mock_client_get.call_count, 4)
        # Verify page 2 request included pageToken
        p2_url = mock_client_get.call_args_list[2][0][0]
        self.assertIn("pageToken=token_page_2", p2_url)

    def test_reconcile_gmail_draft_incomplete_pagination_raises_error(self):
        """Verify bounded pagination raises ReconciliationIncompleteError when max_pages reached with uninspected drafts remaining."""
        page1_list = MagicMock(status_code=200)
        page1_list.json.return_value = {
            "drafts": [{"id": "draft_unmatched_1"}],
            "nextPageToken": "token_page_2"
        }
        page1_det = MagicMock(status_code=200)
        page1_det.json.return_value = {
            "id": "draft_unmatched_1",
            "message": {"payload": {"headers": [], "body": {"data": ""}}}
        }

        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="mock_token")), \
             patch("backend.google_service._client_get", new=AsyncMock(side_effect=[page1_list, page1_det])):
            with self.assertRaises(ReconciliationIncompleteError):
                asyncio.run(reconcile_gmail_draft(
                    self.user_id,
                    "appr_incomplete",
                    expected_to="to@example.com",
                    max_pages=1  # Limit to 1 page so next page is not fetched
                ))

    def test_reconcile_gmail_draft_first_draft_marker_match_content_mismatch_second_matches(self):
        """Verify when first draft has matching marker but mismatched content, reconciliation continues and adopts second matching draft."""
        appr_id = f"appr_cont_{uuid.uuid4().hex[:6]}"
        expected_to = "recipient@firm.com"
        expected_subject = "Quarterly Report"
        expected_body = "Here is the verified quarterly financial summary."

        list_resp = MagicMock(status_code=200)
        list_resp.json.return_value = {
            "drafts": [{"id": "draft_mismatch_content"}, {"id": "draft_valid_match"}]
        }

        # Draft 1: matching marker, but mismatched subject & body
        det_resp_1 = MagicMock(status_code=200)
        det_resp_1.json.return_value = {
            "id": "draft_mismatch_content",
            "message": {
                "payload": {
                    "headers": [
                        {"name": "X-Assistant-Approval-Id", "value": appr_id},
                        {"name": "To", "value": expected_to},
                        {"name": "Subject", "value": "Old Mismatched Subject"},
                    ],
                    "body": {"data": base64.urlsafe_b64encode(b"Outdated body").decode("ascii")}
                }
            }
        }

        # Draft 2: matching marker and exact content match
        raw_b64_2 = base64.urlsafe_b64encode(expected_body.encode("utf-8")).decode("ascii")
        det_resp_2 = MagicMock(status_code=200)
        det_resp_2.json.return_value = {
            "id": "draft_valid_match",
            "message": {
                "payload": {
                    "headers": [
                        {"name": "X-Assistant-Approval-Id", "value": appr_id},
                        {"name": "To", "value": expected_to},
                        {"name": "Subject", "value": expected_subject},
                    ],
                    "body": {"data": raw_b64_2}
                }
            }
        }

        mock_client_get = AsyncMock(side_effect=[list_resp, det_resp_1, det_resp_2])
        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="mock_token")), \
             patch("backend.google_service._client_get", new=mock_client_get):
            reconciled = asyncio.run(reconcile_gmail_draft(
                self.user_id,
                appr_id,
                expected_to=expected_to,
                expected_subject=expected_subject,
                expected_body=expected_body
            ))

        self.assertEqual(reconciled, "draft_valid_match")
        self.assertEqual(mock_client_get.call_count, 3)

    def test_reconcile_gmail_draft_marker_match_content_mismatch_no_match_returns_confirmed_absence(self):
        """Verify matching marker with mismatched content and no valid match returns None only after completing search."""
        appr_id = f"appr_no_match_{uuid.uuid4().hex[:6]}"
        expected_to = "recipient@firm.com"
        expected_subject = "Quarterly Report"
        expected_body = "Here is the report."

        list_resp = MagicMock(status_code=200)
        list_resp.json.return_value = {
            "drafts": [{"id": "draft_marker_only"}, {"id": "draft_unrelated"}]
        }

        # Draft 1: marker matches, recipient differs
        det_resp_1 = MagicMock(status_code=200)
        det_resp_1.json.return_value = {
            "id": "draft_marker_only",
            "message": {
                "payload": {
                    "headers": [
                        {"name": "X-Assistant-Approval-Id", "value": appr_id},
                        {"name": "To", "value": "different@firm.com"},
                        {"name": "Subject", "value": expected_subject},
                    ],
                    "body": {"data": base64.urlsafe_b64encode(expected_body.encode("utf-8")).decode("ascii")}
                }
            }
        }

        # Draft 2: completely unrelated draft
        det_resp_2 = MagicMock(status_code=200)
        det_resp_2.json.return_value = {
            "id": "draft_unrelated",
            "message": {
                "payload": {
                    "headers": [
                        {"name": "X-Assistant-Approval-Id", "value": "other_approval"},
                        {"name": "To", "value": "other@firm.com"},
                        {"name": "Subject", "value": "Other Subject"},
                    ],
                    "body": {"data": base64.urlsafe_b64encode(b"Other body").decode("ascii")}
                }
            }
        }

        mock_client_get = AsyncMock(side_effect=[list_resp, det_resp_1, det_resp_2])
        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="mock_token")), \
             patch("backend.google_service._client_get", new=mock_client_get):
            reconciled = asyncio.run(reconcile_gmail_draft(
                self.user_id,
                appr_id,
                expected_to=expected_to,
                expected_subject=expected_subject,
                expected_body=expected_body
            ))

        self.assertIsNone(reconciled)
        # Verify search inspected both drafts before concluding absence
        self.assertEqual(mock_client_get.call_count, 3)

    def test_reconcile_gmail_draft_marker_mismatch_first_page_match_on_subsequent_page(self):
        """Verify matching marker with mismatched content on page 1 does not halt pagination; matching draft on page 2 is adopted."""
        appr_id = f"appr_p2_{uuid.uuid4().hex[:6]}"
        expected_to = "recipient@firm.com"
        expected_subject = "Quarterly Report"
        expected_body = "Final approved copy."

        # Page 1: has draft with matching marker but mismatched body, plus nextPageToken
        page1_list = MagicMock(status_code=200)
        page1_list.json.return_value = {
            "drafts": [{"id": "draft_p1_altered"}],
            "nextPageToken": "token_for_p2"
        }
        page1_det = MagicMock(status_code=200)
        page1_det.json.return_value = {
            "id": "draft_p1_altered",
            "message": {
                "payload": {
                    "headers": [
                        {"name": "X-Assistant-Approval-Id", "value": appr_id},
                        {"name": "To", "value": expected_to},
                        {"name": "Subject", "value": expected_subject},
                    ],
                    "body": {"data": base64.urlsafe_b64encode(b"Corrupted body draft").decode("ascii")}
                }
            }
        }

        # Page 2: has valid matching draft
        page2_list = MagicMock(status_code=200)
        page2_list.json.return_value = {
            "drafts": [{"id": "draft_p2_correct"}]
        }
        raw_b64_p2 = base64.urlsafe_b64encode(expected_body.encode("utf-8")).decode("ascii")
        page2_det = MagicMock(status_code=200)
        page2_det.json.return_value = {
            "id": "draft_p2_correct",
            "message": {
                "payload": {
                    "headers": [
                        {"name": "X-Assistant-Approval-Id", "value": appr_id},
                        {"name": "To", "value": expected_to},
                        {"name": "Subject", "value": expected_subject},
                    ],
                    "body": {"data": raw_b64_p2}
                }
            }
        }

        mock_client_get = AsyncMock(side_effect=[page1_list, page1_det, page2_list, page2_det])
        with patch("backend.google_service.get_valid_access_token", new=AsyncMock(return_value="mock_token")), \
             patch("backend.google_service._client_get", new=mock_client_get):
            reconciled = asyncio.run(reconcile_gmail_draft(
                self.user_id,
                appr_id,
                expected_to=expected_to,
                expected_subject=expected_subject,
                expected_body=expected_body,
                max_pages=5
            ))

        self.assertEqual(reconciled, "draft_p2_correct")
        self.assertEqual(mock_client_get.call_count, 4)
        p2_url = mock_client_get.call_args_list[2][0][0]
        self.assertIn("pageToken=token_for_p2", p2_url)

    def test_approval_action_no_new_draft_creation_when_reconciliation_indeterminate(self):
        """Verify when reconciliation is indeterminate, no new draft is created and uncertain state is preserved."""
        appr_id = f"appr_rec_indet_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', 'recipient@domain.com', 'Subject', 'Reason', 'Medium', 'Content', 'approved', 'creating', '2026-01-01T00:00:00Z')
        """, (appr_id, self.user_id))
        conn.commit()
        conn.close()

        mock_create = AsyncMock()
        mock_reconcile = AsyncMock(side_effect=ReconciliationNetworkError("Timeout during reconciliation"))

        with patch("backend.google_service.create_gmail_draft", new=mock_create), \
             patch("backend.google_service.reconcile_gmail_draft", new=mock_reconcile):
            resp = self.client.post(f"/api/user/approvals/{appr_id}/action", json={"action": "approve"})

        # Must return 409 Conflict
        self.assertEqual(resp.status_code, 409)
        self.assertIn("outcome is still uncertain", resp.json().get("detail", ""))

        # Must NOT call create_gmail_draft
        mock_create.assert_not_called()

        # Database state must remain approved and creating
        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (appr_id,)).fetchone()
        conn.close()
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["gmail_draft_id"], "creating")

    # ---------------------------------------------------------
    # Recovery & Visibility for Uncertain Draft Approvals
    # ---------------------------------------------------------
    def test_uncertain_approval_visible_in_dashboard_after_refresh(self):
        """Verify approvals with status='approved' and gmail_draft_id='creating' are returned by /api/user/data."""
        appr_id = f"appr_uncert_dash_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', 'recipient@domain.com', 'Quarterly Review', 'Drafting quarterly review', 'Medium', 'Review content', 'approved', 'creating', '2026-01-01T00:00:00Z')
        """, (appr_id, self.user_id))
        conn.commit()
        conn.close()

        resp = self.client.get("/api/user/data")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        apprs = data.get("approvals", [])
        matched = [a for a in apprs if a["id"] == appr_id]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["status"], "approved")
        self.assertEqual(matched[0]["gmail_draft_id"], "creating")

    def test_uncertain_approval_does_not_appear_as_ordinary_pending(self):
        """Verify uncertain approval has status='approved' and gmail_draft_id='creating', distinct from ordinary status='pending'."""
        pending_id = f"appr_pend_{uuid.uuid4().hex[:6]}"
        uncertain_id = f"appr_uncert_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', 'p@domain.com', 'Pending Subj', 'Reason', 'Medium', 'Body', 'pending', NULL, '2026-01-01T00:00:00Z')
        """, (pending_id, self.user_id))
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', 'u@domain.com', 'Uncertain Subj', 'Reason', 'Medium', 'Body', 'approved', 'creating', '2026-01-01T00:00:00Z')
        """, (uncertain_id, self.user_id))
        conn.commit()
        conn.close()

        resp = self.client.get("/api/user/data")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        apprs = data.get("approvals", [])
        p_item = next(a for a in apprs if a["id"] == pending_id)
        u_item = next(a for a in apprs if a["id"] == uncertain_id)

        # Clear classification distinction:
        self.assertEqual(p_item["status"], "pending")
        self.assertIsNone(p_item.get("gmail_draft_id"))
        self.assertEqual(u_item["status"], "approved")
        self.assertEqual(u_item.get("gmail_draft_id"), "creating")

    def test_reconciliation_endpoint_finds_draft_and_safely_adopts_id(self):
        """Verify POST /api/user/approvals/{id}/reconcile adopts matching draft and returns outcome=match_found."""
        appr_id = f"appr_rec_succ_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', 'client@firm.com', 'Meeting Notes', 'Followup', 'Medium', 'Here are the notes.', 'approved', 'creating', '2026-01-01T00:00:00Z')
        """, (appr_id, self.user_id))
        conn.commit()
        conn.close()

        with patch("backend.google_service.reconcile_gmail_draft", new=AsyncMock(return_value="draft_verified_888")):
            resp = self.client.post(f"/api/user/approvals/{appr_id}/reconcile")

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data.get("success"))
        self.assertEqual(data.get("outcome"), "match_found")
        self.assertEqual(data.get("gmail_draft_id"), "draft_verified_888")

        # Verify database updated
        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (appr_id,)).fetchone()
        conn.close()
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["gmail_draft_id"], "draft_verified_888")

    def test_reconciliation_endpoint_confirms_absence_preserves_uncertain_state(self):
        """Verify completed search confirming absence returns outcome=confirmed_absence without resetting state or creating draft."""
        appr_id = f"appr_rec_abs_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', 'client@firm.com', 'Meeting Notes', 'Followup', 'Medium', 'Here are the notes.', 'approved', 'creating', '2026-01-01T00:00:00Z')
        """, (appr_id, self.user_id))
        conn.commit()
        conn.close()

        with patch("backend.google_service.reconcile_gmail_draft", new=AsyncMock(return_value=None)):
            resp = self.client.post(f"/api/user/approvals/{appr_id}/reconcile")

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data.get("success"))
        self.assertEqual(data.get("outcome"), "confirmed_absence")
        self.assertEqual(data.get("gmail_draft_id"), "creating")

        # Database state MUST remain approved + creating
        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (appr_id,)).fetchone()
        conn.close()
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["gmail_draft_id"], "creating")

    def test_reconciliation_endpoint_network_failure_preserves_uncertain_state(self):
        """Verify network failure during reconciliation returns outcome=reconciliation_indeterminate and preserves creating state."""
        appr_id = f"appr_rec_net_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', 'client@firm.com', 'Meeting Notes', 'Followup', 'Medium', 'Here are the notes.', 'approved', 'creating', '2026-01-01T00:00:00Z')
        """, (appr_id, self.user_id))
        conn.commit()
        conn.close()

        with patch("backend.google_service.reconcile_gmail_draft", new=AsyncMock(side_effect=ReconciliationNetworkError("Connection timed out"))):
            resp = self.client.post(f"/api/user/approvals/{appr_id}/reconcile")

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertFalse(data.get("success"))
        self.assertEqual(data.get("outcome"), "reconciliation_indeterminate")
        self.assertEqual(data.get("gmail_draft_id"), "creating")

        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (appr_id,)).fetchone()
        conn.close()
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["gmail_draft_id"], "creating")

    def test_reconciliation_endpoint_auth_failure_preserves_uncertain_state(self):
        """Verify authentication error returns structured reauth_required and preserves creating state."""
        appr_id = f"appr_rec_auth_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', 'client@firm.com', 'Meeting Notes', 'Followup', 'Medium', 'Here are the notes.', 'approved', 'creating', '2026-01-01T00:00:00Z')
        """, (appr_id, self.user_id))
        conn.commit()
        conn.close()

        with patch("backend.google_service.reconcile_gmail_draft", new=AsyncMock(side_effect=GoogleAuthRequiredError("Token revoked"))):
            resp = self.client.post(f"/api/user/approvals/{appr_id}/reconcile")

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertFalse(data.get("success"))
        self.assertEqual(data.get("outcome"), "reconciliation_indeterminate")
        self.assertEqual(data.get("code"), "GOOGLE_AUTH_REQUIRED")
        self.assertTrue(data.get("reauth_required"))

        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (appr_id,)).fetchone()
        conn.close()
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["gmail_draft_id"], "creating")

    def test_no_create_gmail_draft_during_reconciliation(self):
        """Verify create_gmail_draft is NEVER called during reconciliation, even on absence or retry."""
        appr_id = f"appr_rec_nocreate_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', 'client@firm.com', 'Meeting Notes', 'Followup', 'Medium', 'Here are the notes.', 'approved', 'creating', '2026-01-01T00:00:00Z')
        """, (appr_id, self.user_id))
        conn.commit()
        conn.close()

        mock_create = AsyncMock()
        with patch("backend.google_service.create_gmail_draft", new=mock_create), \
             patch("backend.google_service.reconcile_gmail_draft", new=AsyncMock(return_value=None)):
            resp = self.client.post(f"/api/user/approvals/{appr_id}/reconcile")

        self.assertEqual(resp.status_code, 200)
        mock_create.assert_not_called()

    def test_repeated_and_concurrent_reconciliation_cannot_overwrite_real_id(self):
        """Verify reconciliation cannot overwrite an already resolved real Gmail draft ID with a stale result."""
        appr_id = f"appr_rec_noover_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', 'client@firm.com', 'Meeting Notes', 'Followup', 'Medium', 'Here are the notes.', 'approved', 'draft_existing_real_999', '2026-01-01T00:00:00Z')
        """, (appr_id, self.user_id))
        conn.commit()
        conn.close()

        mock_reconcile = AsyncMock(return_value="draft_stale_new_000")
        with patch("backend.google_service.reconcile_gmail_draft", new=mock_reconcile):
            resp = self.client.post(f"/api/user/approvals/{appr_id}/reconcile")

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data.get("gmail_draft_id"), "draft_existing_real_999")
        # reconcile_gmail_draft was NOT called because item was already resolved
        mock_reconcile.assert_not_called()

        conn = get_db()
        row = conn.execute("SELECT status, gmail_draft_id FROM user_approvals WHERE id = ?", (appr_id,)).fetchone()
        conn.close()
        self.assertEqual(row["gmail_draft_id"], "draft_existing_real_999")

    def test_reconciliation_cross_user_forbidden(self):
        """Verify user B cannot invoke reconciliation on user A's approval item (anti-probing 404)."""
        appr_id = f"appr_user_a_{uuid.uuid4().hex[:6]}"
        other_user_id = f"other_user_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute(
            "INSERT INTO users (id, email, name, created_at) VALUES (?, ?, ?, ?)",
            (other_user_id, f"{other_user_id}@example.com", "Other User", "2026-01-01T00:00:00Z"),
        )
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', 'client@firm.com', 'Meeting Notes', 'Followup', 'Medium', 'Here are the notes.', 'approved', 'creating', '2026-01-01T00:00:00Z')
        """, (appr_id, other_user_id))
        conn.commit()
        conn.close()

        try:
            resp = self.client.post(f"/api/user/approvals/{appr_id}/reconcile")
            self.assertEqual(resp.status_code, 404)
        finally:
            conn = get_db()
            conn.execute("DELETE FROM user_approvals WHERE user_id = ?", (other_user_id,))
            conn.execute("DELETE FROM users WHERE id = ?", (other_user_id,))
            conn.commit()
            conn.close()

    def test_reconciliation_rejected_or_pending_not_permitted(self):
        """Verify reconciliation is rejected with HTTP 400 if invoked on pending or rejected items."""
        pend_id = f"appr_pend_rejtest_{uuid.uuid4().hex[:6]}"
        rej_id = f"appr_rej_rejtest_{uuid.uuid4().hex[:6]}"
        conn = get_db()
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', 'p@domain.com', 'Subj', 'Reason', 'Medium', 'Body', 'pending', NULL, '2026-01-01T00:00:00Z')
        """, (pend_id, self.user_id))
        conn.execute("""
            INSERT INTO user_approvals (id, user_id, type, target, subject, reason, risk_level, draft_content, status, gmail_draft_id, created_at)
            VALUES (?, ?, 'Email Draft', 'r@domain.com', 'Subj', 'Reason', 'Medium', 'Body', 'rejected', NULL, '2026-01-01T00:00:00Z')
        """, (rej_id, self.user_id))
        conn.commit()
        conn.close()

        resp_pend = self.client.post(f"/api/user/approvals/{pend_id}/reconcile")
        self.assertEqual(resp_pend.status_code, 400)
        self.assertIn("pending", resp_pend.json().get("detail", "").lower())

        resp_rej = self.client.post(f"/api/user/approvals/{rej_id}/reconcile")
        self.assertEqual(resp_rej.status_code, 400)
        self.assertIn("rejected", resp_rej.json().get("detail", "").lower())


if __name__ == "__main__":
    unittest.main()
