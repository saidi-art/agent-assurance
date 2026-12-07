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


def test_grade_marks_source_and_self_assessment():
    att = m.grade(
        card_url="https://sub.kubeai.info/.well-known/agent-card.json",
        card_body=None,
        card=None,
        fetch_error="HTTP 404",
        probe_result=None,
        registry_entry_url=None,
        source_registry="a2aregistry.org",
    )
    assert att["source"] == "checker"
    assert att["self_assessment"] is True


def test_grade_marks_third_party_not_self_assessment():
    att = m.grade(
        card_url="https://example.com/.well-known/agent-card.json",
        card_body=None,
        card=None,
        fetch_error="HTTP 404",
        probe_result=None,
        registry_entry_url=None,
        source_registry="a2aregistry.org",
    )
    assert att["self_assessment"] is False


def test_store_append_assigns_next_id(tmp_path):
    import json as _json

    seed = {
        "schema_version": 1,
        "generated_at": "x",
        "attestations": [{"attestation_id": "att-2026-0064"}],
    }
    seed_path = tmp_path / "seed.json"
    seed_path.write_text(_json.dumps(seed), encoding="utf-8")
    store = m.LedgerStore(local_path=str(tmp_path / "store.json"))
    old_seed = m.SEED_LEDGER_PATH
    m.SEED_LEDGER_PATH = str(seed_path)
    try:
        record = store.append({"published_at": "2026-12-07T00:00:00Z", "agent": {}})
    finally:
        m.SEED_LEDGER_PATH = old_seed
    from datetime import datetime, timezone as _tz

    assert record["attestation_id"] == f"att-{datetime.now(_tz.utc).year}-0065"
    state, generation = store.load()
    assert len(state["attestations"]) == 2
    assert generation is None  # local mode carries no GCS generation


def test_store_skips_nonstandard_ids_when_numbering(tmp_path):
    store = m.LedgerStore(local_path=str(tmp_path / "store.json"))
    old_seed = m.SEED_LEDGER_PATH
    m.SEED_LEDGER_PATH = str(tmp_path / "missing.json")  # empty seed
    try:
        store.append({"agent": {}})
        record = store.append({"agent": {}})
    finally:
        m.SEED_LEDGER_PATH = old_seed
    from datetime import datetime, timezone as _tz

    assert record["attestation_id"] == f"att-{datetime.now(_tz.utc).year}-0002"


def test_check_persists_to_the_shared_store(tmp_path, monkeypatch):
    import json as _json
    from datetime import datetime, timezone as _tz

    store = m.LedgerStore(local_path=str(tmp_path / "store.json"))
    monkeypatch.setattr(m, "get_store", lambda: store)
    monkeypatch.setattr(m, "SEED_LEDGER_PATH", str(tmp_path / "missing.json"))
    with TestClient(m.app) as client:
        m.fetch_card = lambda url: (_json.dumps(CARD).encode(), 200)
        m.probe = lambda url: {"url": url, "status_code": 200, "ok": True, "detail": "HTTP 200"}
        resp = client.post("/check", json={"card_url": "https://example.com"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["attestation_id"] == f"att-{datetime.now(_tz.utc).year}-0001"
    assert body["source"] == "checker"
    assert body["self_assessment"] is False
    assert "store_write" not in body
    state, _ = store.load()
    assert [a["attestation_id"] for a in state["attestations"]] == [body["attestation_id"]]


def test_store_write_failure_is_flagged_not_hidden(monkeypatch):
    class BrokenStore:
        def append(self, att):
            raise m.StoreError("no bucket")

    monkeypatch.setattr(m, "get_store", lambda: BrokenStore())
    with TestClient(m.app) as client:
        m.fetch_card = lambda url: (_ for _ in ()).throw(__import__("httpx").ConnectError("boom"))
        resp = client.post("/check", json={"card_url": "https://down.example.com"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["store_write"] == "failed"
    assert body["check_status"] == "check_failed"
