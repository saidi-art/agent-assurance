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
