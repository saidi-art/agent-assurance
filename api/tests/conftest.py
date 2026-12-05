import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "api"))

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
from functools import lru_cache  # noqa: E402

NOW = "2026-12-01T10:00:00Z"


@pytest.fixture
def client(tmp_path, monkeypatch):
    ledger = {
        "schema_version": 1,
        "generated_at": NOW,
        "attestations": [
            {
                "attestation_id": "att-real-1",
                "published_at": "2026-11-20T10:00:00Z",
                "source_registry": "a2aregistry.org",
                "agent": {
                    "name": "Real Agent",
                    "card_url": "https://real.example/.well-known/agent-card.json",
                    "card_sha256": "0" * 64,
                },
                "summary": {"claims_total": 2, "claims_pass": 2, "claims_fail": 0, "claims_unverified": 0},
                "claims": [
                    {"id": "c1", "claim": "Answers a question", "check_type": "automated", "result": "pass"},
                    {"id": "c2", "claim": "Returns valid data", "check_type": "automated", "result": "pass"},
                ],
            },
            {
                "attestation_id": "att-self-1",
                "published_at": "2026-11-25T10:00:00Z",
                "source_registry": "Own agent card",
                "agent": {"name": "KubeAI Agent Assurance", "card_url": "https://assurance.kubeai.info/.well-known/agent-card.json"},
                "summary": {},
                "claims": [],
            },
            {
                "attestation_id": "att-specimen-1",
                "specimen": True,
                "published_at": "2026-11-01T10:00:00Z",
                "source_registry": "specimen-registry.example",
                "agent": {"name": "Specimen Agent", "card_url": "https://specimen.example/.well-known/agent-card.json"},
                "summary": {},
                "claims": [],
            },
        ],
    }
    path = tmp_path / "attestations.json"
    path.write_text(json.dumps(ledger), encoding="utf-8")
    monkeypatch.setattr(main, "LEDGER_PATH", path)
    monkeypatch.setattr(main, "_ledger_cached", lru_cache(maxsize=1)(lambda stamp: ledger))
    return TestClient(main.app)
