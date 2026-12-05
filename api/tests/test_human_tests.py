"""M5 human testing on demand (spec v0.4 section 4.5)."""

import json

import pytest

import main


@pytest.fixture
def ht(tmp_path, monkeypatch):
    path = tmp_path / "human-tests.json"
    monkeypatch.setenv("HT_STORE_PATH", str(path))
    monkeypatch.delenv("HT_STORE_GCS_BUCKET", raising=False)
    sent = []
    monkeypatch.setattr(
        main,
        "_ht_send_email",
        lambda to, subject, text: sent.append({"to": to, "subject": subject, "text": text}) or "sent",
    )
    monkeypatch.setattr(main, "HT_QUOTES_INBOX", "quotes@kubeai.info", raising=False)
    return {"path": path, "sent": sent}


def _store(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"requests": []}


def _card(**body):
    out = {"card_url": "https://acme.example/.well-known/agent-card.json", "claims": ["Answers questions"], "contact": "buyer@acme.example"}
    out.update(body)
    return out


def test_create_returns_received_and_emails_quotes(client, ht):
    r = client.post("/v1/human-tests", json=_card())
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "received"
    assert body["request_id"].startswith("ht-")
    assert len(ht["sent"]) == 1
    sent = ht["sent"][0]
    assert sent["to"] == "quotes@kubeai.info"
    assert body["request_id"] in sent["subject"]
    assert _card()["card_url"] in sent["text"]
    assert "Answers questions" in sent["text"]
    stored = _store(ht["path"])["requests"][0]
    assert stored["status"] == "received"
    assert stored["email_to_quotes"] == "sent"
    import re
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", stored["created_at"])


def test_http_card_url_rejected(client, ht):
    r = client.post("/v1/human-tests", json=_card(card_url="http://acme.example/.well-known/agent-card.json"))
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_request"
    assert _store(ht["path"])["requests"] == []


def test_check_failed_card_is_accepted(client, ht):
    r = client.post("/v1/human-tests", json=_card(card_url="https://broken.example/.well-known/agent-card.json"))
    assert r.status_code == 201


def test_open_limit_five_per_caller(client, ht):
    for _ in range(5):
        assert client.post("/v1/human-tests", json=_card()).status_code == 201
    r = client.post("/v1/human-tests", json=_card(claims=["one more"]))
    assert r.status_code == 429
    assert r.json()["error"] == "too_many_open_requests"
    store = _store(ht["path"])
    store["requests"][0]["status"] = "completed"
    ht["path"].write_text(json.dumps(store))
    assert client.post("/v1/human-tests", json=_card()).status_code == 201


def test_get_status_and_completed_attestation(client, ht):
    request_id = client.post("/v1/human-tests", json=_card()).json()["request_id"]
    body = client.get(f"/v1/human-tests/{request_id}").json()
    assert body["status"] == "received"
    assert "attestation_id" not in body
    store = _store(ht["path"])
    store["requests"][0]["status"] = "completed"
    store["requests"][0]["attestation_id"] = "att-2026-0100"
    ht["path"].write_text(json.dumps(store))
    body = client.get(f"/v1/human-tests/{request_id}").json()
    assert body["status"] == "completed"
    assert body["attestation_id"] == "att-2026-0100"


def test_get_unknown_id(client):
    assert client.get("/v1/human-tests/ht-9999-0001").status_code == 404
    assert client.get("/v1/human-tests/ht-9999-0001").json()["error"] == "not_found"


def _admin_post(client, request_id, payload, token="good"):
    return client.post(
        f"/v1/admin/human-tests/{request_id}/status",
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.fixture
def admin_env(monkeypatch):
    email = "sa@tongues-516304.iam.gserviceaccount.com"
    monkeypatch.setenv("ADMIN_INVOKER_EMAIL", email)
    monkeypatch.setattr(main, "_verify_admin_token", lambda token, audience: {"email": email, "email_verified": True})


def test_admin_requires_token(client, ht):
    assert client.post("/v1/admin/human-tests/ht-x/status", json={"status": "quoted"}).status_code == 401


def test_admin_rejects_bad_token(client, ht, admin_env, monkeypatch):
    monkeypatch.setattr(main, "_verify_admin_token", lambda token, audience: (_ for _ in ()).throw(ValueError("bad signature")))
    r = _admin_post(client, "ht-x", {"status": "quoted"}, token="forged")
    assert r.status_code == 401


def test_admin_moves_every_status_and_completes(client, ht, admin_env):
    request_id = client.post("/v1/human-tests", json=_card()).json()["request_id"]
    for status, payload in (
        ("quoted", {"status": "quoted", "quote_url": "https://quote.example/ht-1"}),
        ("accepted", {"status": "accepted"}),
        ("scheduled", {"status": "scheduled"}),
        ("completed", {"status": "completed", "attestation_id": "att-2026-0100"}),
    ):
        r = _admin_post(client, request_id, payload)
        assert r.status_code == 200, status
        assert r.json()["status"] == status
    final = client.get(f"/v1/human-tests/{request_id}").json()
    assert final["attestation_id"] == "att-2026-0100"
    store = _store(ht["path"])["requests"][0]
    assert [h["status"] for h in store["history"]] == ["received", "quoted", "accepted", "scheduled", "completed"]
    quote_mail = [m for m in ht["sent"] if m["to"] == _card()["contact"] and "quoted" in m["subject"].lower()]
    assert len(quote_mail) == 1
    assert "https://quote.example/ht-1" in quote_mail[0]["text"]


def test_admin_validation(client, ht, admin_env):
    request_id = client.post("/v1/human-tests", json=_card()).json()["request_id"]
    assert _admin_post(client, request_id, {"status": "quoted"}).status_code == 400
    assert _admin_post(client, request_id, {"status": "bogus"}).status_code == 400
    assert _admin_post(client, request_id, {"status": "completed"}).status_code == 400


def test_no_price_in_any_response(client, ht, admin_env):
    request_id = client.post("/v1/human-tests", json=_card()).json()["request_id"]
    _admin_post(client, request_id, {"status": "quoted", "quote_url": "https://quote.example/ht-1"})
    for path in (f"/v1/human-tests/{request_id}", "/v1/coverage", "/health"):
        blob = json.dumps(client.get(path).json()).lower()
        assert "price" not in blob and "usd" not in blob
