"""Tests for the M2c signing layer: canonical JSON, detached JWS, key handling."""

import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

import checker.main as m
from checker import signing

REPO = Path(__file__).resolve().parents[2]

CARD = {
    "name": "Example Agent",
    "description": "Does example things.",
    "url": "https://example.com/a2a",
    "version": "1.0.0",
    "capabilities": {"streaming": False, "pushNotifications": False},
    "defaultInputModes": ["text"],
    "defaultOutputModes": ["text"],
    "skills": [{"id": "lookup", "name": "Lookup", "description": "Looks things up."}],
}


@pytest.fixture
def key_env(monkeypatch):
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode("utf-8")
    signing.reset_key_cache()
    monkeypatch.setenv(signing.ENV_VAR, pem)
    yield key
    signing.reset_key_cache()


@pytest.fixture
def no_key_env(monkeypatch):
    signing.reset_key_cache()
    monkeypatch.delenv(signing.ENV_VAR, raising=False)
    yield
    signing.reset_key_cache()


def test_canonical_orders_keys_by_utf16_code_units():
    # U+E000 sorts before U+1F600 by code point, after it by UTF-16 code
    # unit (the astral plane encodes as a D83D surrogate): RFC 8785 says
    # the UTF-16 order wins.
    doc = {"\ue000": "bmp-private", "\U0001f600": "astral"}
    text = signing.canonicalize(doc).decode("utf-8")
    assert text.index("\U0001f600") < text.index("\ue000")


def test_canonical_is_compact_and_escapes_minimally():
    doc = {"b": 1, "a": "tab\there\u0001there\"quoted\"caf\u00e9"}
    text = signing.canonicalize(doc).decode("utf-8")
    assert text == '{"a":"tab\\there\\u0001there\\"quoted\\"caf\u00e9","b":1}'
    assert " " not in text


def test_canonical_rejects_floats():
    with pytest.raises(ValueError):
        signing.canonicalize({"score": 99.5})


def test_sign_and_verify_roundtrip(key_env):
    record = {"attestation_id": "att-2026-0001", "summary": {"claims_pass": 2}, "claims": []}
    signed = signing.sign_record(record)
    assert signed["signature"] != record.get("signature")
    ok, reason = signing.verify_record(signed, signing.jwks())
    assert ok is True and reason == "valid"
    # The original record is left untouched.
    assert "signature" not in record


def test_one_byte_change_fails_verification(key_env):
    record = {
        "attestation_id": "att-2026-0001",
        "summary": {"claims_total": 9, "claims_pass": 9},
        "claims": [{"id": "c1", "result": "pass"}],
        "signature": None,
    }
    signed = signing.sign_record(record)
    ok, _ = signing.verify_record(signed, signing.jwks())
    assert ok is True

    tampered = json.loads(json.dumps(signed))
    tampered["summary"]["claims_total"] = 8  # a single-byte change to the record
    ok, reason = signing.verify_record(tampered, signing.jwks())
    assert ok is False and "verify" in reason


def test_no_key_degrades_to_unsigned(no_key_env):
    record = {"attestation_id": "att-2026-0001", "claims": []}
    signed = signing.sign_record(record)
    assert signed["signature"] is None
    assert signing.jwks() is None
    ok, reason = signing.verify_record(signed, {"keys": []})
    assert ok is False and reason == "unsigned"


def test_header_and_kid_match_the_jwks(key_env):
    signed = signing.sign_record({"attestation_id": "att-2026-0001"})
    import base64

    header_b64 = signed["signature"].partition("..")[0]
    header = json.loads(base64.urlsafe_b64decode(signing._pad(header_b64)))
    jwk = signing.jwks()["keys"][0]
    assert header["alg"] == "EdDSA" and header["b64"] is False and header["crit"] == ["b64"]
    assert header["kid"] == jwk["kid"] and jwk["kty"] == "OKP" and jwk["crv"] == "Ed25519"


def test_grade_emits_verdict_fields(no_key_env):
    att = m.grade(
        card_url="https://example.com/.well-known/agent-card.json",
        card_body=b"{}",
        card=CARD,
        fetch_error=None,
        probe_result={"url": "https://example.com/a2a", "status_code": 200, "ok": True, "detail": "HTTP 200"},
        registry_entry_url=None,
        source_registry=None,
    )
    assert att["observed_not_endorsed"] is True
    assert att["contest_url"] == "mailto:corrections@kubeai.info"
    assert att["signature"] is None
    assert att["published_at"].endswith("Z") and "." not in att["published_at"]
    assert att["expires_at"] == signing.expiry_of(att["published_at"])


def test_store_append_signs_with_the_final_id(key_env, tmp_path):
    store = m.LedgerStore(local_path=str(tmp_path / "ledger.json"))
    stored = store.append({"published_at": "2026-12-07T00:00:00Z", "agent": {}, "claims": []})
    import re

    assert re.fullmatch(r"att-\d{4}-\d{4}", stored["attestation_id"])
    ok, reason = signing.verify_record(stored, signing.jwks())
    assert ok is True and reason == "valid"
    # What came back off disk still verifies (the signature covers the final id).
    on_disk = json.loads((tmp_path / "ledger.json").read_text(encoding="utf-8"))["attestations"][0]
    ok, reason = signing.verify_record(on_disk, signing.jwks())
    assert ok is True and reason == "valid"


def test_api_and_checker_signing_modules_are_identical():
    api_bytes = (REPO / "api" / "signing.py").read_bytes()
    checker_bytes = (REPO / "checker" / "signing.py").read_bytes()
    assert api_bytes == checker_bytes, "api/signing.py and checker/signing.py drifted"
