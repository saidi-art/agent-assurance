"""Scheduler sweep route (Hark 17 Dec brief): auth, proxy, failure alert.

The weekly Cloud Scheduler job and the manual trigger both call
POST /internal/sweep on the public API with a service-account ID token; the
route verifies the caller, proxies to the checker's /sweep, and emails
quotes@kubeai.info on any failure (unreachable, checker error, store writes).
"""

import sys
from pathlib import Path

import httpx
import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "api"))

import main  # noqa: E402

SA = "sched@example.iam.gserviceaccount.com"
CHECKER = "https://checker.example"


def _wire(client, monkeypatch, *, allowed=SA, checker=CHECKER, claims=None, post=None, mint="tok"):
    monkeypatch.setattr(main, "SWEEP_TRIGGER_EMAILS", allowed)
    monkeypatch.setattr(main, "CHECKER_URL", checker)
    monkeypatch.setattr(main, "_verify_admin_token", lambda token, audience: claims or {"email": SA, "email_verified": True})
    monkeypatch.setattr(main, "_checker_id_token", lambda audience: mint)
    sent = []
    monkeypatch.setattr(
        main, "_ht_send_email", lambda to, subject, text: sent.append((to, subject, text)) or "sent"
    )
    if post is not None:
        monkeypatch.setattr(main.httpx, "post", post)
    return sent


def test_requires_a_token(client, monkeypatch):
    sent = _wire(client, monkeypatch)
    resp = client.post("/internal/sweep", json={})
    assert resp.status_code == 401
    assert sent == []


def test_rejects_a_token_from_another_account(client, monkeypatch):
    sent = _wire(client, monkeypatch, claims={"email": "other@example.iam", "email_verified": True})
    resp = client.post("/internal/sweep", json={}, headers={"Authorization": "Bearer x"})
    assert resp.status_code == 401
    assert sent == []


def test_rejects_an_unverified_claim(client, monkeypatch):
    sent = _wire(client, monkeypatch, claims={"email": SA, "email_verified": False})
    resp = client.post("/internal/sweep", json={}, headers={"Authorization": "Bearer x"})
    assert resp.status_code == 401
    assert sent == []


def test_needs_the_trigger_allowlist_configured(client, monkeypatch):
    _wire(client, monkeypatch, allowed=" , ")
    resp = client.post("/internal/sweep", json={}, headers={"Authorization": "Bearer x"})
    assert resp.status_code == 503
    assert resp.json()["error"] == "sweep_not_configured"


def test_needs_the_checker_url(client, monkeypatch):
    _wire(client, monkeypatch, checker="")
    resp = client.post("/internal/sweep", json={}, headers={"Authorization": "Bearer x"})
    assert resp.status_code == 503
    assert resp.json()["error"] == "checker_not_configured"


def test_proxies_the_sweep_and_returns_the_body(client, monkeypatch):
    calls = {}

    def post(url, json=None, headers=None, timeout=None):
        calls.update(url=url, json=json, headers=headers, timeout=timeout)
        return httpx.Response(
            200,
            json={"requested": 1, "checked": 1, "pass": 1, "fail": 0, "unreachable": 0, "store_write_failed": 0, "attestation_ids": ["att-1"]},
        )

    sent = _wire(client, monkeypatch, post=post)
    resp = client.post("/internal/sweep", json={"max_age_days": 7}, headers={"Authorization": "Bearer x"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["checked"] == 1
    assert body["store_write_failed"] == 0
    assert calls["url"] == f"{CHECKER}/sweep"
    assert calls["json"] == {"max_cards": 40, "max_age_days": 7}
    assert calls["headers"]["Authorization"] == "Bearer tok"
    assert sent == []  # a clean run alerts nobody


def test_alerts_when_store_writes_fail(client, monkeypatch):
    def post(url, **kwargs):
        return httpx.Response(
            200,
            json={"requested": 2, "checked": 2, "pass": 1, "fail": 0, "unreachable": 0, "store_write_failed": 2, "attestation_ids": ["att-a", "att-b"]},
        )

    sent = _wire(client, monkeypatch, post=post)
    resp = client.post("/internal/sweep", json={}, headers={"Authorization": "Bearer x"})
    assert resp.status_code == 200
    assert len(sent) == 1
    to, subject, text = sent[0]
    assert to == "quotes@kubeai.info"
    assert "sweep failure" in subject
    assert "store_write_failed=2" in text


def test_alerts_when_the_checker_is_unreachable(client, monkeypatch):
    def post(url, **kwargs):
        raise httpx.ConnectError("boom")

    sent = _wire(client, monkeypatch, post=post)
    resp = client.post("/internal/sweep", json={}, headers={"Authorization": "Bearer x"})
    assert resp.status_code == 502
    assert len(sent) == 1
    assert "checker unreachable" in sent[0][1]


def test_alerts_when_the_checker_errors(client, monkeypatch):
    def post(url, **kwargs):
        return httpx.Response(500, text="boom")

    sent = _wire(client, monkeypatch, post=post)
    resp = client.post("/internal/sweep", json={}, headers={"Authorization": "Bearer x"})
    assert resp.status_code == 502
    assert len(sent) == 1


def test_alerts_when_the_checker_answers_non_json(client, monkeypatch):
    def post(url, **kwargs):
        return httpx.Response(200, text="not json")

    sent = _wire(client, monkeypatch, post=post)
    resp = client.post("/internal/sweep", json={}, headers={"Authorization": "Bearer x"})
    assert resp.status_code == 502
    assert len(sent) == 1
