"""ISO 8601 UTC guard for every time field the API emits (5 Dec work order).

Fails on any non-ISO time field in /health, /v1/coverage, /v1/verification
and /v1/attestations/{id}, and proves a display string in the ledger can
never reach a caller.
"""

import json
import re
from functools import lru_cache

import pytest

import main
from fastapi.testclient import TestClient

ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
TIME_FIELDS = set(main.TIME_FIELDS)


def _walk(value, path=""):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _walk(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _walk(item, f"{path}[{index}]")
    else:
        yield path, value


def _assert_iso(body):
    for path, value in _walk(body):
        leaf = path.rsplit(".", 1)[-1].split("[")[0]
        if leaf in TIME_FIELDS and value is not None:
            assert ISO_UTC.match(str(value)), f"{path} is not ISO 8601 UTC: {value!r}"


def test_every_time_field_is_iso(client):
    cases = [
        ("/health", None),
        ("/v1/coverage", None),
        ("/v1/verification", {"card_url": "https://real.example/.well-known/agent-card.json"}),
        ("/v1/verification", {"card_url": "https://unknown.example/.well-known/agent-card.json"}),
        ("/v1/attestations/att-real-1", None),
    ]
    for path, params in cases:
        response = client.get(path, params=params)
        assert response.status_code == 200, path
        _assert_iso(response.json())


def test_display_string_times_are_normalised(client, monkeypatch, tmp_path):
    ledger = {
        "schema_version": 1,
        "generated_at": "Sat 2026-11-21 7:06 PM CET (UTC+01:00)",
        "attestations": [
            {
                "attestation_id": "att-display-1",
                "published_at": "Sat 2026-11-21 7:06 PM CET (UTC+01:00)",
                "source_registry": "a2aregistry.org",
                "agent": {"name": "Display Agent", "card_url": "https://display.example/.well-known/agent-card.json"},
                "summary": {"claims_total": 1, "claims_pass": 1, "claims_fail": 0, "claims_unverified": 0},
                "claims": [{"id": "c1", "claim": "Does a thing", "check_type": "automated", "result": "pass"}],
            }
        ],
    }
    path = tmp_path / "attestations.json"
    path.write_text(json.dumps(ledger), encoding="utf-8")
    monkeypatch.setattr(main, "LEDGER_PATH", path)
    monkeypatch.setattr(main, "_ledger_cached", lru_cache(maxsize=1)(lambda stamp: ledger))
    c = TestClient(main.app)

    health = c.get("/health").json()
    assert health["ledger_generated_at"] == "2026-11-21T18:06:00Z"

    coverage = c.get("/v1/coverage").json()
    assert coverage["newest_attestation"] == "2026-11-21T18:06:00Z"
    assert coverage["oldest_attestation"] == "2026-11-21T18:06:00Z"
    _assert_iso(coverage)

    verdict = c.get("/v1/verification", params={"card_url": "https://display.example/.well-known/agent-card.json"}).json()
    assert verdict["checked_at"] == "2026-11-21T18:06:00Z"
    _assert_iso(verdict)


def test_null_time_fields_stay_null(client):
    body = client.get("/v1/verification", params={"card_url": "https://unknown.example/.well-known/agent-card.json"}).json()
    assert body["checked_at"] is None
