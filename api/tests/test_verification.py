"""M2 cached-lookup tests (spec v0.3 sections 3, 4.1, 7 milestone M2)."""
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

import main

REPO = Path(__file__).resolve().parents[2]
CARD = "https://real.example/.well-known/agent-card.json"


@pytest.fixture
def live_client(monkeypatch):
    """TestClient pointed at the real repository ledger."""
    path = REPO / "data" / "attestations.json"
    ledger = json.loads(path.read_text(encoding="utf-8"))
    monkeypatch.setattr(main, "LEDGER_PATH", path)
    monkeypatch.setattr(main, "_ledger_cached", lambda stamp: ledger)
    return TestClient(main.app)


@pytest.fixture
def frozen_now(monkeypatch):
    monkeypatch.setattr(main, "_now", lambda: datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc))


def test_missing_card_url_is_400(client):
    r = client.get("/v1/verification")
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_url"


def test_invalid_card_url_is_400(client):
    r = client.get("/v1/verification", params={"card_url": "not-a-url"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_url"


def test_fresh_true_is_503_until_m3(client):
    r = client.get("/v1/verification", params={"card_url": CARD, "fresh": "true"})
    assert r.status_code == 503
    assert r.json()["error"] == "checker_unavailable"


def test_check_id_is_400_until_m3(client):
    r = client.get("/v1/verification", params={"check_id": "chk-1"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_request"


def test_lookup_by_card_url(client):
    r = client.get("/v1/verification", params={"card_url": CARD})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "checked"
    assert body["source"] == "ledger"
    assert body["attestation_id"] == "att-real-1"
    assert body["attestation_url"] == "https://assurance.kubeai.info/attestations/att-real-1"
    assert body["checked_at"] == "2026-11-20T10:00:00Z"
    assert body["summary"] == {"claims_total": 2, "claims_pass": 2, "claims_fail": 0, "claims_unverified": 0}
    assert body["check_types"] == {"automated": 2, "behavior": 0, "human": 0}
    assert body["human_tested"] is False
    assert body["assurance_level"] == "automated"
    assert body["self_assessment"] is False
    assert body["definition"].startswith("https://assurance.kubeai.info/how-it-works")
    assert "utm_campaign=o11" in body["human_test_request_url"]


def test_lookup_by_base_url(client):
    r = client.get("/v1/verification", params={"card_url": "https://real.example"})
    assert r.status_code == 200
    assert r.json()["attestation_id"] == "att-real-1"


def test_normalisation_variants(client):
    variants = [
        "HTTPS://REAL.EXAMPLE/.well-known/agent-card.json",
        "https://REAL.example/.well-known/agent-card.json?cachebust=1",
        "https://real.example/.well-known/agent-card.json/",
        "https://real.example/",
        "https://real.example",
    ]
    for variant in variants:
        r = client.get("/v1/verification", params={"card_url": variant})
        assert r.status_code == 200, variant
        assert r.json()["attestation_id"] == "att-real-1", variant


def test_unknown_card_is_no_record_200(client):
    r = client.get("/v1/verification", params={"card_url": "https://unknown.example/.well-known/agent-card.json"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "no_record"
    assert body["assurance_level"] == "none"
    assert body["human_tested"] is False
    assert body["human_test_request_url"].startswith("https://assurance.kubeai.info/contact")


def test_specimens_never_resolve(client):
    r = client.get("/v1/verification", params={"card_url": "https://specimen.example/.well-known/agent-card.json"})
    assert r.status_code == 200
    assert r.json()["status"] == "no_record"


def test_self_assessment_flagged(client):
    r = client.get("/v1/verification", params={"card_url": "https://assurance.kubeai.info/.well-known/agent-card.json"})
    assert r.status_code == 200
    assert r.json()["self_assessment"] is True
    r = client.get("/v1/verification", params={"card_url": CARD})
    assert r.json()["self_assessment"] is False


def test_staleness_boundaries(frozen_now, client):
    # frozen_now = 2026-12-01; published 2026-11-20 -> 11 days, not stale.
    r = client.get("/v1/verification", params={"card_url": CARD})
    body = r.json()
    assert body["age_days"] == 11
    assert body["stale"] is False


def test_staleness_over_14_days(client, monkeypatch):
    monkeypatch.setattr(main, "_now", lambda: datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc))
    r = client.get("/v1/verification", params={"card_url": CARD})
    body = r.json()
    assert body["age_days"] == 15
    assert body["stale"] is True


def test_assurance_level_is_weakest_type_covering_every_checked_claim():
    def att(claims):
        return {"claims": claims}

    human = {"check_type": "human", "result": "pass"}
    behavior = {"check_type": "behavior", "result": "fail"}
    automated = {"check_type": "automated", "result": "pass"}
    unverified = {"check_type": "automated", "result": "unverified"}
    assert main._assurance_level(att([human, human])) == "human_tested"
    assert main._assurance_level(att([human, automated])) == "automated"
    assert main._assurance_level(att([behavior, human])) == "behavior_tested"
    assert main._assurance_level(att([automated, automated])) == "automated"
    assert main._assurance_level(att([behavior, behavior])) == "behavior_tested"
    # Unverified probes do not constrain the level.
    assert main._assurance_level(att([unverified, automated])) == "automated"
    assert main._assurance_level(att([unverified])) == "none"
    assert main._assurance_level(att([])) == "none"


def test_human_tested_flag_follows_human_checks(client, monkeypatch):
    ledger = {
        "schema_version": 1,
        "generated_at": "2026-12-01T10:00:00Z",
        "attestations": [
            {
                "attestation_id": "att-human-1",
                "published_at": "2026-11-30T10:00:00Z",
                "agent": {"name": "Human Tested", "card_url": "https://human.example/.well-known/agent-card.json"},
                "summary": {"claims_total": 1, "claims_pass": 1, "claims_fail": 0, "claims_unverified": 0},
                "claims": [{"id": "c1", "claim": "Does the thing", "check_type": "human", "result": "pass"}],
            }
        ],
    }
    monkeypatch.setattr(main, "_ledger_cached", lambda stamp: ledger)
    r = client.get("/v1/verification", params={"card_url": "https://human.example/.well-known/agent-card.json"})
    body = r.json()
    assert body["human_tested"] is True
    assert body["assurance_level"] == "human_tested"
    assert body["check_types"]["human"] == 1


def test_card_changed_since_check(client, monkeypatch):
    monkeypatch.setattr(main, "_CARD_SHA_CACHE", {})
    # Recorded hash matches the live card.
    monkeypatch.setattr(main, "_fetch_live_card_sha256", lambda url: "0" * 64)
    r = client.get("/v1/verification", params={"card_url": CARD})
    assert r.json()["card_changed_since_check"] is False
    # Live card differs.
    monkeypatch.setattr(main, "_fetch_live_card_sha256", lambda url: "1" * 64)
    r = client.get("/v1/verification", params={"card_url": CARD})
    assert r.json()["card_changed_since_check"] is True
    # No hash recorded at check time: unknown, never guessed.
    r = client.get("/v1/verification", params={"card_url": "https://assurance.kubeai.info/.well-known/agent-card.json"})
    assert r.json()["card_changed_since_check"] is None
    # Live card unreachable: unknown.
    monkeypatch.setattr(main, "_fetch_live_card_sha256", lambda url: None)
    r = client.get("/v1/verification", params={"card_url": CARD})
    assert r.json()["card_changed_since_check"] is None


def test_no_price_strings_in_verification(client):
    urls = [
        ("/v1/verification", {"card_url": CARD}),
        ("/v1/verification", {"card_url": "https://unknown.example/.well-known/agent-card.json"}),
        ("/v1/verification", {"card_url": "https://assurance.kubeai.info/.well-known/agent-card.json"}),
    ]
    for path, params in urls:
        body = client.get(path, params=params).text.lower()
        assert "usd" not in body and "price" not in body and "€" not in body, path


def test_full_ledger_done_criteria(live_client):
    """Spec M2 done-criteria: every non-specimen attestation resolves by card
    URL and by base URL; specimens never resolve; count stated in the PR."""
    ledger = json.loads((REPO / "data" / "attestations.json").read_text(encoding="utf-8"))
    reals = [a for a in ledger["attestations"] if a.get("specimen") is not True]
    specimens = [a for a in ledger["attestations"] if a.get("specimen") is True]
    assert len(reals) == 55
    assert len(specimens) == 6
    for att in reals:
        card = att["agent"]["card_url"]
        r = live_client.get("/v1/verification", params={"card_url": card})
        assert r.status_code == 200, card
        body = r.json()
        assert body["status"] == "checked", card
        assert body["attestation_id"] == att["attestation_id"], card
        parts = urlsplit(card)
        base = f"{parts.scheme}://{parts.netloc}"
        rb = live_client.get("/v1/verification", params={"card_url": base})
        assert rb.status_code == 200, base
        assert rb.json()["attestation_id"] == att["attestation_id"], base
    for att in specimens:
        card = (att.get("agent") or {}).get("card_url")
        if not card:
            continue
        r = live_client.get("/v1/verification", params={"card_url": card})
        assert r.json()["status"] == "no_record", card


def test_verdict_signature_null_for_unsigned_record(client):
    """Pre-M2c records carry no signature; the verdict still exposes the field."""
    r = client.get("/v1/verification", params={"card_url": CARD})
    assert r.status_code == 200
    assert r.json()["signature"] is None


def test_verdict_includes_signature_when_present(monkeypatch):
    """M2c close-out: /v1/verification exposes the attestation's signature."""
    ledger = {
        "schema_version": 1,
        "generated_at": "2026-12-01T10:00:00Z",
        "attestations": [
            {
                "attestation_id": "att-real-1",
                "published_at": "2026-11-20T10:00:00Z",
                "source_registry": "a2aregistry.org",
                "agent": {
                    "name": "Real Agent",
                    "card_url": CARD,
                    "card_sha256": "0" * 64,
                },
                "summary": {"claims_total": 2, "claims_pass": 2, "claims_fail": 0, "claims_unverified": 0},
                "claims": [
                    {"id": "c1", "claim": "Answers a question", "check_type": "automated", "result": "pass"},
                    {"id": "c2", "claim": "Returns valid data", "check_type": "automated", "result": "pass"},
                ],
                "signature": "eyJhbGciOiJFZERTQSJ9..c2ln",
            }
        ],
    }
    monkeypatch.setattr(main, "_ledger_cached", lambda stamp: ledger)
    from fastapi.testclient import TestClient
    c = TestClient(main.app)
    r = c.get("/v1/verification", params={"card_url": CARD})
    assert r.status_code == 200
    assert r.json()["signature"] == "eyJhbGciOiJFZERTQSJ9..c2ln"
