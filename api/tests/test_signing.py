"""Tests for the M2c API surface: JWKS endpoint, unsigned augmentation, the human-test upgrade."""

import json
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "checker"))
import signing  # noqa: E402  (byte-identical to api/signing.py; a drift test holds in both suites)

import main  # noqa: E402

NOW = "2026-12-01T10:00:00Z"


def _pem() -> str:
    key = Ed25519PrivateKey.generate()
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode("utf-8")


@pytest.fixture
def key_env(monkeypatch):
    monkeypatch.setenv(signing.ENV_VAR, _pem())
    signing.reset_key_cache()
    yield
    signing.reset_key_cache()


@pytest.fixture
def no_key_env(monkeypatch):
    signing.reset_key_cache()
    monkeypatch.delenv(signing.ENV_VAR, raising=False)
    yield
    signing.reset_key_cache()


def make_client(ledger, tmp_path, monkeypatch):
    path = tmp_path / "attestations.json"
    path.write_text(json.dumps(ledger), encoding="utf-8")
    monkeypatch.setattr(main, "LEDGER_PATH", path)
    monkeypatch.setattr(main, "_ledger_cached", lru_cache(maxsize=1)(lambda stamp: ledger))
    monkeypatch.setattr(main, "_HT_UPGRADE_CACHE", {})
    return TestClient(main.app)


def test_jwks_endpoint_is_404_without_a_key(client, no_key_env):
    r = client.get("/.well-known/jwks.json")
    assert r.status_code == 404
    assert r.json()["error"] == "not_found"


def test_jwks_endpoint_serves_the_public_half(client, key_env):
    r = client.get("/.well-known/jwks.json")
    assert r.status_code == 200
    key = r.json()["keys"][0]
    assert key["kty"] == "OKP" and key["crv"] == "Ed25519"
    assert len(key["x"]) == 43 and key["kid"].startswith("ed25519-")


def test_legacy_attestation_gains_fields_and_null_signature(client, no_key_env):
    body = client.get("/v1/attestations/att-real-1").json()
    assert body["signature"] is None
    assert body["observed_not_endorsed"] is True
    assert body["contest_url"] == "mailto:corrections@kubeai.info"
    assert body["expires_at"] == "2026-12-04T10:00:00Z"


def test_signed_attestation_serves_verbatim_and_verifies(tmp_path, monkeypatch, key_env):
    record = {
        "attestation_id": "att-2026-0099",
        "published_at": "2026-12-01T09:00:00Z",
        "source": "checker",
        "self_assessment": False,
        "observed_not_endorsed": True,
        "contest_url": signing.CONTEST_URL,
        "expires_at": signing.expiry_of("2026-12-01T09:00:00Z"),
        "agent": {"name": "Signed Agent", "card_url": "https://signed.example/.well-known/agent-card.json"},
        "summary": {"claims_total": 1, "claims_pass": 1, "claims_fail": 0, "claims_unverified": 0},
        "claims": [{"id": "c1", "claim": "Answers", "check_type": "automated", "result": "pass"}],
        "check_status": "graded",
        "check_detail": "",
    }
    signed = signing.sign_record(record)
    ledger = {"schema_version": 1, "generated_at": NOW, "attestations": [signed]}
    client = make_client(ledger, tmp_path, monkeypatch)

    served = client.get("/v1/attestations/att-2026-0099")
    assert served.status_code == 200
    assert served.json() == signed  # byte-identical: serving changed nothing

    jwks_doc = client.get("/.well-known/jwks.json").json()
    ok, reason = signing.verify_record(served.json(), jwks_doc)
    assert ok is True and reason == "valid"

    verdict = client.get("/v1/verification?card_url=https://signed.example").json()
    assert verdict["status"] == "checked"
    assert verdict["attestation_id"] == "att-2026-0099"
    assert verdict["observed_not_endorsed"] is True
    assert verdict["expires_at"] == "2026-12-15T09:00:00Z"
    assert verdict["contest_url"] == "mailto:corrections@kubeai.info"


def test_verdict_gains_fields_on_the_existing_fixture(client, no_key_env):
    body = client.get("/v1/verification?card_url=https://real.example").json()
    assert body["observed_not_endorsed"] is True
    assert body["expires_at"] == "2026-12-04T10:00:00Z"
    assert body["contest_url"] == "mailto:corrections@kubeai.info"
    no_record = client.get("/v1/verification?card_url=https://nowhere.example").json()
    assert no_record["contest_url"] == "mailto:corrections@kubeai.info"
    assert no_record["human_tested"] is False


def _auto_att(att_id, published, card="https://human.example/.well-known/agent-card.json"):
    return {
        "attestation_id": att_id,
        "published_at": published,
        "source": "checker",
        "agent": {"name": "Human Example", "card_url": card},
        "summary": {"claims_total": 1, "claims_pass": 1, "claims_fail": 0, "claims_unverified": 0},
        "claims": [{"id": "c1", "claim": "Answers", "check_type": "automated", "result": "pass"}],
    }


def _human_att(att_id, published, card="https://human.example/.well-known/agent-card.json", specimen=False):
    return {
        "attestation_id": att_id,
        "published_at": published,
        "specimen": specimen,
        "source": "checker",
        "agent": {"name": "Human Example", "card_url": card},
        "summary": {"claims_total": 1, "claims_pass": 1, "claims_fail": 0, "claims_unverified": 0},
        "claims": [{"id": "h1", "claim": "Answers like a human tester saw", "check_type": "human", "result": "pass"}],
    }


def _ht_store(tmp_path, records):
    path = tmp_path / "human-tests.json"
    path.write_text(json.dumps({"requests": records}), encoding="utf-8")
    return path


def test_completed_human_test_upgrades_the_verdict(tmp_path, monkeypatch):
    ledger = {
        "schema_version": 1,
        "generated_at": NOW,
        "attestations": [
            _human_att("att-2026-0001", "2026-11-20T10:00:00Z"),
            _auto_att("att-2026-0002", "2026-12-01T10:00:00Z"),
        ],
    }
    store = _ht_store(tmp_path, [{"request_id": "ht-2026-0001", "status": "completed", "attestation_id": "att-2026-0001"}])
    monkeypatch.setenv("HT_STORE_PATH", str(store))
    client = make_client(ledger, tmp_path, monkeypatch)
    body = client.get("/v1/verification?card_url=https://human.example").json()
    assert body["human_tested"] is True
    assert body["assurance_level"] == "human_tested"
    # The newest attestation is still the automated one.
    assert body["attestation_id"] == "att-2026-0002"


def test_specimen_linked_human_test_changes_nothing(tmp_path, monkeypatch):
    ledger = {
        "schema_version": 1,
        "generated_at": NOW,
        "attestations": [
            _human_att("att-2026-0003", "2026-11-20T10:00:00Z", specimen=True),
            _auto_att("att-2026-0004", "2026-12-01T10:00:00Z"),
        ],
    }
    store = _ht_store(tmp_path, [{"request_id": "ht-2026-0002", "status": "completed", "attestation_id": "att-2026-0003"}])
    monkeypatch.setenv("HT_STORE_PATH", str(store))
    client = make_client(ledger, tmp_path, monkeypatch)
    body = client.get("/v1/verification?card_url=https://human.example").json()
    assert body["human_tested"] is False
    assert body["assurance_level"] == "automated"


def test_quoted_human_test_does_not_upgrade(tmp_path, monkeypatch):
    ledger = {"schema_version": 1, "generated_at": NOW, "attestations": [_auto_att("att-2026-0005", "2026-12-01T10:00:00Z")]}
    store = _ht_store(tmp_path, [{"request_id": "ht-2026-0003", "status": "quoted", "attestation_id": None}])
    monkeypatch.setenv("HT_STORE_PATH", str(store))
    client = make_client(ledger, tmp_path, monkeypatch)
    body = client.get("/v1/verification?card_url=https://human.example").json()
    assert body["human_tested"] is False and body["assurance_level"] == "automated"


def test_verify_py_offline(tmp_path, key_env):
    record = {"attestation_id": "att-2026-0077", "published_at": "2026-12-01T09:00:00Z", "summary": {"score": 100}}
    signed = signing.sign_record(record)
    good = tmp_path / "good.json"
    good.write_text(json.dumps(signed), encoding="utf-8")
    jwks_file = tmp_path / "jwks.json"
    jwks_file.write_text(json.dumps(signing.jwks()), encoding="utf-8")

    ok = subprocess.run(
        [sys.executable, str(REPO / "tools" / "verify.py"), str(good), "--jwks", str(jwks_file)],
        capture_output=True, text=True,
    )
    assert ok.returncode == 0 and "VALID" in ok.stdout

    bad = tmp_path / "bad.json"
    tampered = dict(signed)
    tampered["summary"] = {"score": 99}  # one byte of intent changed
    bad.write_text(json.dumps(tampered), encoding="utf-8")
    fail = subprocess.run(
        [sys.executable, str(REPO / "tools" / "verify.py"), str(bad), "--jwks", str(jwks_file)],
        capture_output=True, text=True,
    )
    assert fail.returncode == 1 and "INVALID" in fail.stdout


def test_api_and_checker_signing_modules_are_identical():
    api_bytes = (REPO / "api" / "signing.py").read_bytes()
    checker_bytes = (REPO / "checker" / "signing.py").read_bytes()
    assert api_bytes == checker_bytes, "api/signing.py and checker/signing.py drifted"
