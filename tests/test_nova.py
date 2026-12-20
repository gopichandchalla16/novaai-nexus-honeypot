"""Tests for NovaAI Nexus Honeypot.

Run from the repository root:  python -m pytest tests -q

Tests named test_known_limitation_* pin down behaviour that is wrong or weak
today. They pass because they describe what the code does now. If you fix the
behaviour, these tests should fail and be rewritten to assert the fixed result.
"""
import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402
import sessions  # noqa: E402
from detector import detect_scam  # noqa: E402
from extractor import extract_intelligence  # noqa: E402
from security import verify_api_key  # noqa: E402


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    sessions.sessions.clear()
    monkeypatch.delenv("API_KEY", raising=False)
    yield
    sessions.sessions.clear()


@pytest.fixture
def client():
    return TestClient(app_module.app)


# ---------------- detector ----------------

def test_detects_urgent_phishing_message_with_high_confidence():
    result = detect_scam("Your account is blocked. Verify now: http://bad.example/x")
    assert result["scamDetected"] is True
    assert result["confidence"] == "high"
    assert result["scamCategory"] == "PHISHING"
    assert "external_link" in result["detectionSignals"]


def test_plain_greeting_is_not_a_scam():
    result = detect_scam("Hello, how are you today?")
    assert result["scamDetected"] is False
    assert result["detectionSignals"] == []


def test_upi_message_is_categorised_as_upi_fraud():
    result = detect_scam("Urgent: send payment to my upi id now")
    assert result["scamDetected"] is True
    assert result["scamCategory"] == "UPI_FRAUD"


def test_urgency_without_financial_or_link_context_is_not_flagged():
    assert detect_scam("Please verify")["scamDetected"] is False


def test_known_limitation_substring_match_treats_know_as_urgency():
    # "now" matches inside "know", so an ordinary sentence is flagged.
    result = detect_scam("I know a good place, send me the bank list later")
    assert result["scamDetected"] is True
    assert "urgency_language" in result["detectionSignals"]


# ---------------- extractor ----------------

def test_extracts_link_upi_bank_and_tactic():
    out = extract_intelligence("Pay to scam@upi now. SBI http://x.co/a")
    assert out["phishingLinks"] == ["http://x.co/a"]
    assert "scam@upi" in out["upiIds"]
    assert out["impersonatedBank"] == "SBI"
    assert "payment_redirection" in out["attackTactics"]


def test_long_message_sample_is_truncated_to_120_chars_plus_ellipsis():
    out = extract_intelligence("a" * 200)
    assert out["messageSample"] == "a" * 120 + "..."


def test_known_limitation_phone_number_is_reported_as_bank_account():
    out = extract_intelligence("Call me on 9876543210")
    assert out["bankAccounts"] == ["9876543210"]


def test_known_limitation_email_address_is_reported_as_upi_id():
    out = extract_intelligence("Write to a.b@example.com")
    assert out["upiIds"] == ["a.b@example.com"]


# ---------------- security ----------------

def test_api_key_allows_any_caller_when_no_key_is_configured():
    assert verify_api_key(None) is True
    assert verify_api_key("anything") is True


def test_api_key_must_match_when_configured(monkeypatch):
    monkeypatch.setenv("API_KEY", "secret")
    assert verify_api_key("secret") is True
    assert verify_api_key("wrong") is False
    assert verify_api_key(None) is False


# ---------------- sessions ----------------

def test_get_session_creates_then_reuses_state():
    first = sessions.get_session("s1")
    first["messages"].append("hi")
    assert sessions.get_session("s1") is first
    assert first["detected"] is False and first["callback_sent"] is False


def test_known_limitation_sessions_live_in_process_memory_only():
    sessions.get_session("s1")
    assert "s1" in sessions.sessions  # plain dict: no expiry, lost on restart


# ---------------- HTTP endpoint ----------------

def post(client, body, key="k"):
    return client.post("/honeypot", json=body, headers={"x-api-key": key})


def test_get_returns_default_reply_with_200(client):
    r = client.get("/honeypot")
    assert r.status_code == 200
    assert r.json()["status"] == "success"


def test_missing_key_header_returns_default_reply_not_401(client):
    r = client.post("/honeypot", json={"sessionId": "a", "message": {"text": "hi"}})
    assert r.status_code == 200
    assert r.json()["reply"] == app_module.DEFAULT_REPLY


def test_wrong_key_returns_default_reply_when_key_configured(client, monkeypatch):
    monkeypatch.setenv("API_KEY", "right")
    r = post(client, {"sessionId": "a", "message": {"text": "Urgent verify account http://x.co"}}, key="wrong")
    assert r.status_code == 200
    assert r.json()["reply"] == app_module.DEFAULT_REPLY
    assert "a" not in sessions.sessions  # request was not processed


def test_malformed_json_still_returns_200_json(client):
    r = client.post("/honeypot", content=b"{not json", headers={"x-api-key": "k"})
    assert r.status_code == 200
    assert r.json()["status"] == "success"


def test_empty_body_returns_default_reply(client):
    r = client.post("/honeypot", content=b"", headers={"x-api-key": "k"})
    assert r.json()["reply"] == app_module.DEFAULT_REPLY


def test_non_dict_message_is_handled(client):
    r = post(client, {"sessionId": "a", "message": "just a string"})
    assert r.status_code == 200


def test_scam_message_gets_high_confidence_reply_and_one_callback(client, monkeypatch):
    sent = []
    monkeypatch.setattr(app_module, "send_callback", sent.append)
    body = {"sessionId": "s9", "message": {"text": "Urgent: account blocked, verify http://bad.example now"}}
    first = post(client, body)
    second = post(client, body)
    assert "worried" in first.json()["reply"]
    assert len(sent) == 1  # callback is sent once per session
    assert sent[0]["sessionId"] == "s9"
    assert sent[0]["scamDetected"] is True
    assert sessions.sessions["s9"]["callback_sent"] is True
    assert second.status_code == 200


def test_benign_message_sends_no_callback(client, monkeypatch):
    sent = []
    monkeypatch.setattr(app_module, "send_callback", sent.append)
    r = post(client, {"sessionId": "b1", "message": {"text": "Lunch tomorrow?"}})
    assert r.status_code == 200
    assert sent == []


def test_unknown_path_returns_json_not_404(client):
    r = client.get("/no/such/path")
    assert r.status_code == 200
    assert r.json()["status"] == "success"
