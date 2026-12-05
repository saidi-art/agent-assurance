"""KubeAI Agent Assurance lookup API - M1 service skeleton.

Serves the published attestation ledger (data/attestations.json) as JSON.
Fixed rules (approved spec v0.3, section 1):
- No price appears in any response body.
- no_record-style absences are successful answers, never errors (404 only for
  an unknown attestation id, per spec 4.2).
- Specimen attestations are excluded from every count and every lookup.
"""

import json
import os
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

LEDGER_PATH = Path(os.environ.get("LEDGER_PATH", "data/attestations.json"))

app = FastAPI(
    title="KubeAI Agent Assurance API",
    version="0.1.0",
    description="Verification lookup for A2A agent cards. Human testing stays a quoted service off this API.",
)


class ApiError(HTTPException):
    def __init__(self, status_code: int, code: str, detail: str):
        super().__init__(status_code=status_code, detail={"error": code, "detail": detail})


@app.exception_handler(HTTPException)
async def error_shape(request: Request, exc: HTTPException):
    """Every error body is {"error": code, "detail": text} (spec section 4, Errors)."""
    if isinstance(exc.detail, dict):
        body = {"error": exc.detail.get("error", "error"), "detail": exc.detail.get("detail", "")}
    else:
        body = {"error": "error", "detail": str(exc.detail)}
    return JSONResponse(status_code=exc.status_code, content=body)


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


@lru_cache(maxsize=1)
def _ledger_cached(stamp: float) -> dict:
    with LEDGER_PATH.open(encoding="utf-8") as fh:
        return json.load(fh)


def ledger() -> dict:
    return _ledger_cached(_mtime(LEDGER_PATH))


def is_specimen(att: dict) -> bool:
    """A specimen is marked specimen: true; the registry name alone is not the test."""
    return att.get("specimen") is True


def real_attestations() -> list:
    return [a for a in ledger().get("attestations", []) if not is_specimen(a)]


def _iso_max(values):
    return max(values) if values else None


def _iso_min(values):
    return min(values) if values else None


@app.get("/healthz")
def healthz():
    return {"ok": True, "ledger_generated_at": ledger().get("generated_at")}


@app.get("/v1/coverage")
def coverage():
    reals = real_attestations()
    registries = Counter(a.get("source_registry") or "unknown" for a in reals)
    published = [a.get("published_at") for a in reals if a.get("published_at")]
    return {
        "ledger_generated_at": ledger().get("generated_at"),
        "registries": [
            {"registry": name, "cards": count} for name, count in sorted(registries.items())
        ],
        "cards_total": len(reals),
        # No on-demand check store exists before M3, so the honest value is 0.
        "fresh_checks_last_30d": 0,
        "newest_attestation": _iso_max(published),
        "oldest_attestation": _iso_min(published),
    }


@app.get("/v1/attestations/{attestation_id}")
def attestation_detail(attestation_id: str):
    for att in ledger().get("attestations", []):
        if att.get("attestation_id") == attestation_id:
            if is_specimen(att):
                # Specimens are excluded from every lookup: treat as unknown.
                raise ApiError(404, "not_found", "Unknown attestation id.")
            return att
    raise ApiError(404, "not_found", "Unknown attestation id.")
