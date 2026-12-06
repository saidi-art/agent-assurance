"""Tests for the M2b checker: URL normalisation, card validation, grading."""

from fastapi.testclient import TestClient

import checker.main as m

CARD = {
    "name": "Example Agent",
    "description": "Does example things.",
    "url": "https://example.com/a2a",
    "version": "1.0.0",
    "capabilities": {"streaming": False, "pushNotifications": False},
    "defaultInputModes": ["text"],
    "defaultOutputModes": ["text"],
    "skills": [{"id": "lookup", "name": "Lookup", "description": "Looks things up.", "tags": ["search"]}],
}


def test_normalise_accepts_base_url():
    assert m.normalise_card_url("HTTPS://Example.com") == "https://example.com/.well-known/agent-card.json"


def test_normalise_keeps_wellknown_path():
    got = m.normalise_card_url("https://example.com/.well-known/agent-card.json")
    assert got == "https://example.com/.well-known/agent-card.json"


def test_normalise_rejects_http():
    try:
        m.normalise_card_url("http://example.com")
        assert False, "expected 400"
    except m.ApiError as exc:
        assert exc.status == 400


def test_validate_good_card():
    ok, problems = m.validate_card(CARD)
    assert ok and not problems


def test_validate_missing_skills():
    bad = {k: v for k, v in CARD.items() if k != "skills"}
    ok, problems = m.validate_card(bad)
    assert not ok and any("skills" in p for p in problems)


def test_check_endpoint_graded():
    with TestClient(m.app) as client:
        m.fetch_card = lambda url: (b"{}" if False else __import__("json").dumps(CARD).encode(), 200)
        m.probe = lambda url: {"url": url, "status_code": 200, "ok": True, "detail": "HTTP 200"}
        resp = client.post("/check", json={"card_url": "https://example.com"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["agent"]["card_url"] == "https://example.com/.well-known/agent-card.json"
    assert body["agent"]["card_sha256"]
    assert body["check_status"] == "graded"
    assert body["summary"]["claims_total"] == 3 and body["summary"]["claims_pass"] == 3
    assert body["claims"][0]["check_type"] == "automated"
    assert body["attestation_id"].startswith("att-") and len(body["attestation_id"]) <= 32


def test_check_endpoint_check_failed():
    with TestClient(m.app) as client:
        m.fetch_card = lambda url: (_ for _ in ()).throw(__import__("httpx").ConnectError("boom"))
        resp = client.post("/check", json={"card_url": "https://down.example.com"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["check_status"] == "check_failed"
    assert body["summary"]["claims_fail"] == 1 and body["summary"]["score"] == 0
    assert "ConnectError" in body["claims"][0]["note"]
