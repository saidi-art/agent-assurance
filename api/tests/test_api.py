def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "ledger_generated_at": "2026-12-01T10:00:00Z", "ledger_source": "file"}


def test_coverage_excludes_specimens(client):
    r = client.get("/v1/coverage")
    assert r.status_code == 200
    body = r.json()
    assert body["cards_total"] == 2
    assert {row["registry"]: row["cards"] for row in body["registries"]} == {
        "a2aregistry.org": 1,
        "Own agent card": 1,
    }
    assert body["newest_attestation"] == "2026-11-25T10:00:00Z"
    assert body["oldest_attestation"] == "2026-11-20T10:00:00Z"


def test_attestation_detail_found(client):
    r = client.get("/v1/attestations/att-real-1")
    assert r.status_code == 200
    assert r.json()["agent"]["name"] == "Real Agent"


def test_attestation_detail_unknown_is_404_json(client):
    r = client.get("/v1/attestations/att-nope")
    assert r.status_code == 404
    assert r.json() == {"error": "not_found", "detail": "Unknown attestation id."}


def test_specimens_never_resolve(client):
    r = client.get("/v1/attestations/att-specimen-1")
    assert r.status_code == 404
    assert r.json()["error"] == "not_found"


def test_no_price_strings_in_any_response(client):
    for url in ("/health", "/v1/coverage", "/v1/attestations/att-real-1"):
        body = client.get(url).text.lower()
        assert "usd" not in body and "price" not in body and "€" not in body


def test_coverage_counts_distinct_cards_on_recheck(monkeypatch, tmp_path):
    # Hark, 9 Dec: a re-check must not inflate cards_total. One card, two
    # ledger rows: the batch-imported row from 13 Nov and the checker's fresh
    # re-check from 8 Dec. Coverage must read one card, latest row wins.
    import json
    from datetime import datetime, timezone
    from functools import lru_cache

    from fastapi.testclient import TestClient

    import main

    ledger = {
        "schema_version": 1,
        "generated_at": "2026-12-08T10:00:00Z",
        "attestations": [
            {
                "attestation_id": "att-2026-0051",
                "published_at": "2026-11-13T10:00:00Z",
                "source_registry": "a2aregistry.org",
                "agent": {"name": "Itin", "card_url": "https://itin.example/.well-known/agent-card.json"},
                "summary": {},
                "claims": [],
            },
            {
                "attestation_id": "att-2026-0100",
                "published_at": "2026-12-08T10:00:00Z",
                "source": "checker",
                "source_registry": "a2aregistry.org",
                "agent": {"name": "Itin", "card_url": "https://itin.example/.well-known/agent-card.json"},
                "summary": {"claims_total": 1, "claims_pass": 1, "claims_fail": 0, "claims_unverified": 0},
                "claims": [],
            },
        ],
    }
    path = tmp_path / "attestations.json"
    path.write_text(json.dumps(ledger), encoding="utf-8")
    monkeypatch.setattr(main, "LEDGER_PATH", path)
    monkeypatch.setattr(main, "_ledger_cached", lru_cache(maxsize=1)(lambda stamp: ledger))
    monkeypatch.setattr(main, "_now", lambda: datetime(2026, 12, 9, tzinfo=timezone.utc))
    client = TestClient(main.app)
    r = client.get("/v1/coverage").json()
    assert r["cards_total"] == 1
    assert r["registries"] == [{"registry": "a2aregistry.org", "cards": 1}]
    assert r["newest_attestation"] == "2026-12-08T10:00:00Z"
    assert r["oldest_attestation"] == "2026-12-08T10:00:00Z"
    assert r["fresh_checks_last_30d"] == 1
