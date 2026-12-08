"""Tests for the /sweep route and the loud persist path (Hark, 9 Dec)."""

import json
from datetime import datetime, timedelta, timezone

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


def _row(att_id, card_url, published, **extra):
    row = {
        "attestation_id": att_id,
        "published_at": published,
        "source_registry": "a2aregistry.org",
        "agent": {"name": card_url.split("//")[1].split("/")[0], "card_url": card_url},
        "summary": {},
        "claims": [],
    }
    row.update(extra)
    return row


def _seed(tmp_path, rows):
    state = {
        "schema_version": 1,
        "generated_at": "2026-12-09T00:00:00Z",
        "attestations": rows,
    }
    path = tmp_path / "attestations.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    store = m.LedgerStore(local_path=str(path))
    return store, path


def _sweep_client(monkeypatch, tmp_path, rows):
    store, path = _seed(tmp_path, rows)
    monkeypatch.setattr(m, "get_store", lambda: store)
    monkeypatch.setattr(m, "PERSIST_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(m, "fetch_card", lambda url: (json.dumps(CARD).encode(), 200))
    monkeypatch.setattr(m, "probe", lambda url: {"url": url, "status_code": 200, "ok": True, "detail": "HTTP 200"})
    monkeypatch.setattr(
        m, "_check_card_sleep_guard", lambda: None, raising=False
    )
    return TestClient(m.app), path


def test_sweep_rechecks_stale_cards_and_appends(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    stale = _row("att-2026-0050", "https://stale.example/.well-known/agent-card.json",
                 (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    fresh = _row("att-2026-0051", "https://fresh.example/.well-known/agent-card.json",
                 (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    client, path = _sweep_client(monkeypatch, tmp_path, [stale, fresh])
    resp = client.post("/sweep", json={"max_age_days": 7})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["requested"] == 1 and body["checked"] == 1
    assert body["pass"] == 1 and body["fail"] == 0 and body["unreachable"] == 0
    assert body["store_write_failed"] == 0
    state = json.loads(path.read_text(encoding="utf-8"))
    urls = [r["agent"]["card_url"] for r in state["attestations"]]
    assert urls.count("https://fresh.example/.well-known/agent-card.json") == 1
    new_rows = [r for r in state["attestations"] if r["agent"]["card_url"] == "https://stale.example/.well-known/agent-card.json"]
    assert len(new_rows) == 2
    newest = max(new_rows, key=lambda r: r["published_at"])
    assert newest["attestation_id"] == body["attestation_ids"][0]
    assert newest["source"] == "checker"
    assert newest["check_status"] == "graded"
    assert newest["source_registry"] == "a2aregistry.org"
    assert newest["agent"]["registry_entry_url"] is None


def test_sweep_card_urls_filter_and_max_cards(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [
        _row("att-2026-0050", "https://a.example/.well-known/agent-card.json", old),
        _row("att-2026-0051", "https://b.example/.well-known/agent-card.json", old),
        _row("att-2026-0052", "https://c.example/.well-known/agent-card.json", old),
    ]
    client, path = _sweep_client(monkeypatch, tmp_path, rows)
    resp = client.post("/sweep", json={"max_age_days": 7, "card_urls": [
        "https://a.example/.well-known/agent-card.json",
        "https://c.example/.well-known/agent-card.json",
    ], "max_cards": 1})
    assert resp.status_code == 200
    body = resp.json()
    assert body["requested"] == 1  # filter applies first, then the cap
    state = json.loads(path.read_text(encoding="utf-8"))
    assert len(state["attestations"]) == 4


def test_sweep_requires_store(monkeypatch):
    monkeypatch.setattr(m, "get_store", lambda: None)
    client = TestClient(m.app)
    resp = client.post("/sweep", json={})
    assert resp.status_code == 409
    assert resp.json()["error"] == "store_not_configured"


def test_store_write_failure_flags_and_keeps_result(monkeypatch):
    class Failing:
        def append(self, attestation):
            raise m.StoreError("simulated race")

    monkeypatch.setattr(m, "get_store", lambda: Failing())
    monkeypatch.setattr(m, "PERSIST_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(m, "fetch_card", lambda url: (json.dumps(CARD).encode(), 200))
    monkeypatch.setattr(m, "probe", lambda url: {"url": url, "status_code": 200, "ok": True, "detail": "HTTP 200"})
    client = TestClient(m.app)
    resp = client.post("/check", json={"card_url": "https://example.com"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["store_write"] == "failed"
    assert body["check_status"] == "graded"
