"""Loop-close (Hark, 7 Dec): the API reads the checker's shared ledger.

Covers: a fresh checker record surfaces in /v1/verification (stale false,
card hash recorded), /v1/coverage counts checker results as fresh checks,
and a failed store read falls back to the bundled repo ledger.
"""

import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "api"))

import main  # noqa: E402


def _checker_record(card_url="https://fresh.example/.well-known/agent-card.json", age_days=0):
    published = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat()
    return {
        "attestation_id": "att-2026-0099",
        "published_at": published,
        "source": "checker",
        "source_registry": "a2aregistry.org",
        "agent": {
            "name": "Fresh Agent",
            "url": "https://fresh.example/a2a",
            "card_url": card_url,
            "card_sha256": "a" * 64,
        },
        "summary": {"claims_total": 1, "claims_pass": 1, "claims_fail": 0, "claims_unverified": 0},
        "claims": [
            {"id": "c1", "claim": "Publishes a well-formed A2A v1.0 agent card", "check_type": "automated", "result": "pass"}
        ],
    }


def _history_record(card_url="https://ledger.example/.well-known/agent-card.json", age_days=1):
    return {
        "attestation_id": "att-2026-0001",
        "published_at": (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat(),
        "source_registry": "a2aregistry.org",
        "agent": {"name": "Ledger Agent", "card_url": card_url},
        "summary": {"claims_total": 1, "claims_pass": 1, "claims_fail": 0, "claims_unverified": 0},
        "claims": [{"id": "c1", "claim": "x", "check_type": "automated", "result": "pass"}],
    }


def test_verification_serves_fresh_checker_record(client, monkeypatch):
    live = {"schema_version": 1, "generated_at": "2026-12-07T00:00:00Z", "attestations": [_checker_record()]}
    monkeypatch.setattr(main, "_gcs_ledger", lambda: live)
    monkeypatch.setattr(main, "_fetch_live_card_sha256", lambda url: "a" * 64)
    resp = client.get("/v1/verification", params={"card_url": "https://fresh.example"})
    body = resp.json()
    assert body["status"] == "checked"
    assert body["stale"] is False
    assert body["card_changed_since_check"] is False
    assert body["attestation_id"] == "att-2026-0099"
    assert body["self_assessment"] is False
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert body["checked_at"].startswith(today)


def test_coverage_counts_checker_results_as_fresh(client, monkeypatch):
    live = {
        "schema_version": 1,
        "generated_at": "2026-12-07T00:00:00Z",
        "attestations": [
            _checker_record(),
            _checker_record(card_url="https://old.example/.well-known/agent-card.json", age_days=40),
            _history_record(),
        ],
    }
    monkeypatch.setattr(main, "_gcs_ledger", lambda: live)
    body = client.get("/v1/coverage").json()
    assert body["fresh_checks_last_30d"] == 1
    assert body["cards_total"] == 3
    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT")
    assert body["newest_attestation"].startswith(today)


def test_ledger_falls_back_to_file_when_store_unreadable(client, monkeypatch):
    def broken():
        raise RuntimeError("bucket down")

    monkeypatch.setattr(main, "_gcs_ledger", broken)
    body = client.get("/v1/coverage").json()
    # the fixture ledger's one real record is served from the bundled file
    assert body["cards_total"] >= 1


def test_health_reports_ledger_source(client, monkeypatch):
    monkeypatch.setattr(main, "_gcs_ledger", lambda: {"attestations": []})
    assert client.get("/health").json()["ledger_source"] == "gcs"
    monkeypatch.setattr(main, "_gcs_ledger", lambda: None)
    assert client.get("/health").json()["ledger_source"] == "file"


def test_gcs_ledger_read_is_cached_within_ttl(monkeypatch):
    calls = []

    class FakeBlob:
        def download_as_bytes(self):
            calls.append(1)
            return json.dumps(
                {"schema_version": 1, "generated_at": "g", "attestations": [_checker_record()]}
            ).encode()

    class FakeBucket:
        def blob(self, name):
            assert name == "attestations.json"
            return FakeBlob()

    class FakeClient:
        def bucket(self, name):
            assert name == "bkt"
            return FakeBucket()

    monkeypatch.setattr("google.cloud.storage.Client", lambda: FakeClient())
    monkeypatch.setattr(main, "LEDGER_GCS_BUCKET", "bkt")
    main._GCS_LEDGER_CACHE.clear()
    first = main.ledger()
    second = main.ledger()
    assert len(calls) == 1  # second read inside the TTL comes from the cache
    assert first is second
    main._GCS_LEDGER_CACHE.clear()


def test_gcs_ledger_failure_is_not_cached(monkeypatch):
    state = {"fails": 0}

    class FlakyBlob:
        def download_as_bytes(self):
            state["fails"] += 1
            raise RuntimeError("transient")

    class FakeBucket:
        def blob(self, name):
            return FlakyBlob()

    class FakeClient:
        def bucket(self, name):
            return FakeBucket()

    monkeypatch.setattr("google.cloud.storage.Client", lambda: FakeClient())
    monkeypatch.setattr(main, "LEDGER_GCS_BUCKET", "bkt")
    main._GCS_LEDGER_CACHE.clear()
    assert main._gcs_ledger() is None
    assert main._gcs_ledger() is None
    assert state["fails"] == 2  # every call retries, nothing cached as failure
    main._GCS_LEDGER_CACHE.clear()
