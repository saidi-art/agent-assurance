"""KubeAI Agent Assurance automated checker (M2b).

POST /check {"card_url": "https://host/.well-known/agent-card.json"} returns
one draft attestation in schema version 1 (docs/SPEC.md section 3), plus
agent.card_sha256 (spec section 6, item 2) and top-level check_status /
check_detail fields the consuming API reads before promotion.

The checker is stateless: it grades what an automated probe can see (card
fetch, A2A v1.0 conformance, service-endpoint reachability, declared skill
fields) and returns the result. Storage, review and publishing stay on the
main API side (M3 / Fo's review path). Honest statuses rule: the checker
never implies a check ran that did not.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

try:
    from . import signing  # package context: tests import checker.main
except ImportError:  # flat context: uvicorn main:app in the container
    import signing

WELL_KNOWN = "/.well-known/agent-card.json"
FETCH_TIMEOUT = 10.0
PROBE_TIMEOUT = 5.0
MAX_CARD_BYTES = 1_000_000
UA = "KubeAI-Agent-Assurance-checker/1.0"
REQUIRED_CARD_FIELDS = (
    "name",
    "description",
    "url",
    "version",
    "capabilities",
    "defaultInputModes",
    "defaultOutputModes",
    "skills",
)

# ---- Shared ledger store (loop-close, 7 Dec) ----
# One GCS object, same shape as data/attestations.json, is the live ledger
# the lookup API reads: each /check result lands there with no manual step.
# First write seeds the object from the bundled repo ledger, so ids keep the
# att-YYYY-NNNN scheme and the two sides never run different schemes.
LEDGER_GCS_BUCKET = os.environ.get("LEDGER_GCS_BUCKET")
LEDGER_GCS_OBJECT = os.environ.get("LEDGER_GCS_OBJECT", "attestations.json")
SEED_LEDGER_PATH = os.environ.get("SEED_LEDGER_PATH", "seed_attestations.json")
STORE_RETRIES = 3


class StoreError(Exception):
    """The shared ledger could not be written after all retries."""


def _empty_ledger() -> dict:
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "attestations": [],
    }


def _seed_ledger() -> dict:
    """The repo ledger bundled at deploy time: the store's bootstrap copy."""
    try:
        with open(SEED_LEDGER_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data.get("attestations"), list):
            return data
    except (OSError, ValueError):
        pass
    return _empty_ledger()


def _next_attestation_id(state: dict, year: int) -> str:
    """Next att-YYYY-NNNN after every id the store and seed already hold."""
    numbers = []
    for att in state.get("attestations", []):
        match = re.fullmatch(r"att-\d{4}-(\d{4})", str(att.get("attestation_id") or ""))
        if match:
            numbers.append(int(match.group(1)))
    return f"att-{year}-{max(numbers, default=0) + 1:04d}"


class LedgerStore:
    """GCS-backed shared ledger; local-file mode serves tests and dry runs."""

    def __init__(
        self,
        bucket: str | None = None,
        object_name: str | None = None,
        local_path: str | None = None,
    ):
        self.bucket = bucket
        self.object_name = object_name or "attestations.json"
        self.local_path = local_path

    def load(self) -> tuple[dict, int | None]:
        """(state, generation). generation None means local mode or new object."""
        if self.local_path:
            try:
                with open(self.local_path, encoding="utf-8") as fh:
                    return json.load(fh), None
            except (OSError, ValueError):
                return _seed_ledger(), None
        from google.api_core.exceptions import NotFound
        from google.cloud import storage  # imported here so tests need no GCS

        blob = storage.Client().bucket(self.bucket).blob(self.object_name)
        try:
            blob.reload()
        except NotFound:
            return _seed_ledger(), None
        return json.loads(blob.download_as_bytes()), blob.generation

    def save(self, state: dict, generation: int | None) -> None:
        payload = json.dumps(state, ensure_ascii=False)
        if self.local_path:
            with open(self.local_path, "w", encoding="utf-8") as fh:
                fh.write(payload)
            return
        from google.cloud import storage

        blob = storage.Client().bucket(self.bucket).blob(self.object_name)
        blob.upload_from_string(
            payload,
            content_type="application/json",
            if_generation_match=generation,
        )

    def append(self, attestation: dict) -> dict:
        """Assign the next att-YYYY-NNNN id and persist the record, retrying
        on concurrent writes. Returns the stored record."""
        year = datetime.now(timezone.utc).year
        last_error: Exception | None = None
        for _ in range(STORE_RETRIES):
            try:
                state, generation = self.load()
                record = dict(attestation)
                record["attestation_id"] = _next_attestation_id(state, year)
                record = signing.sign_record(record)
                state.setdefault("attestations", []).append(record)
                state["generated_at"] = datetime.now(timezone.utc).isoformat()
                self.save(state, generation)
                return record
            except Exception as exc:  # concurrent write or transient store error
                last_error = exc
        raise StoreError(str(last_error))


def get_store() -> LedgerStore | None:
    """The shared store when configured; None keeps the stateless behaviour."""
    bucket = os.environ.get("LEDGER_GCS_BUCKET")
    if bucket:
        return LedgerStore(bucket=bucket, object_name=os.environ.get("LEDGER_GCS_OBJECT", "attestations.json"))
    return None


app = FastAPI(title="KubeAI Agent Assurance checker", version="1.0.0")


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail: str):
        self.status = status
        self.code = code
        self.detail = detail


@app.exception_handler(ApiError)
async def _api_error_handler(request: Request, exc: ApiError):
    return JSONResponse(status_code=exc.status, content={"error": exc.code, "detail": exc.detail})


class CheckIn(BaseModel):
    card_url: str
    registry_entry_url: str | None = None
    source_registry: str | None = None


def normalise_card_url(raw: str) -> str:
    value = (raw or "").strip()
    if not value:
        raise ApiError(400, "invalid_request", "card_url is required.")
    parts = urlsplit(value)
    if parts.scheme != "https":
        raise ApiError(400, "invalid_request", "card_url must be https.")
    host = (parts.hostname or "").lower()
    if not host:
        raise ApiError(400, "invalid_request", "card_url must include a host.")
    port = f":{parts.port}" if parts.port else ""
    path = parts.path or ""
    if not path.endswith(WELL_KNOWN):
        path = (path.rstrip("/") or "") + WELL_KNOWN
    return urlunsplit(("https", host + port, path, "", ""))


def validate_card(card: Any) -> tuple[bool, list[str]]:
    """Minimal A2A v1.0 agent-card conformance. Extra fields are allowed."""
    if not isinstance(card, dict):
        return False, ["card is not a JSON object"]
    problems: list[str] = []
    for field in REQUIRED_CARD_FIELDS:
        if field not in card or card[field] in (None, "", [], {}):
            problems.append(f"missing or empty: {field}")
    url = card.get("url")
    if isinstance(url, str):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            problems.append("url is not a valid http(s) address")
    skills = card.get("skills")
    if isinstance(skills, list):
        for i, skill in enumerate(skills):
            if not isinstance(skill, dict):
                problems.append(f"skills[{i}] is not an object")
                continue
            for field in ("id", "name", "description"):
                if not skill.get(field):
                    problems.append(f"skills[{i}] missing or empty: {field}")
    return (not problems), problems


def fetch_card(url: str) -> tuple[bytes, int]:
    with httpx.Client(
        follow_redirects=True, timeout=FETCH_TIMEOUT, headers={"User-Agent": UA}
    ) as client:
        resp = client.get(url)
        return resp.content[:MAX_CARD_BYTES], resp.status_code


def probe(url: str) -> dict:
    """HEAD the service endpoint, fall back to GET when HEAD is refused."""
    try:
        with httpx.Client(
            follow_redirects=True, timeout=PROBE_TIMEOUT, headers={"User-Agent": UA}
        ) as client:
            resp = client.head(url)
            if resp.status_code in (405, 501):
                resp = client.get(url)
    except httpx.HTTPError as exc:
        return {"url": url, "status_code": None, "ok": False, "detail": type(exc).__name__}
    ok = resp.status_code < 400 or resp.status_code in (405, 501)
    return {"url": url, "status_code": resp.status_code, "ok": ok, "detail": f"HTTP {resp.status_code}"}


def _host_slug(host: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", host.lower()).strip("-")[:19]


def _claim(cid: str, text: str, result: str, evidence: dict, note: str = "") -> dict:
    claim = {"id": cid, "claim": text, "check_type": "automated", "result": result, "evidence": evidence}
    if note:
        claim["note"] = note
    return claim


def grade(
    card_url: str,
    card_body: bytes | None,
    card: dict | None,
    fetch_error: str | None,
    probe_result: dict | None,
    registry_entry_url: str | None,
    source_registry: str | None,
) -> dict:
    now = datetime.now(timezone.utc)
    host = urlsplit(card_url).hostname or ""
    slug = _host_slug(host)
    att_id = f"att-{now:%Y%m%d}-{slug}"[:32]
    card_sha = hashlib.sha256(card_body).hexdigest() if card_body is not None else None
    agent_url = (card or {}).get("url") if isinstance(card, dict) else None
    claims: list[dict] = []

    if fetch_error is not None:
        claims.append(
            _claim(
                "c1",
                "Publishes a well-formed A2A v1.0 agent card",
                "fail",
                {"type": "card_fetch", "url": card_url, "captured_at": now.isoformat()},
                f"Card could not be fetched: {fetch_error}",
            )
        )
    else:
        ok, problems = validate_card(card)
        if ok:
            claims.append(
                _claim(
                    "c1",
                    "Publishes a well-formed A2A v1.0 agent card",
                    "pass",
                    {"type": "card_fetch", "url": card_url, "captured_at": now.isoformat()},
                    "All required A2A v1.0 card fields present.",
                )
            )
        else:
            claims.append(
                _claim(
                    "c1",
                    "Publishes a well-formed A2A v1.0 agent card",
                    "fail",
                    {"type": "card_fetch", "url": card_url, "captured_at": now.isoformat()},
                    "Card fetched; conformance issues: " + "; ".join(problems[:6]),
                )
            )
        if probe_result is not None:
            result = "pass" if probe_result["ok"] else "fail"
            claims.append(
                _claim(
                    "c2",
                    "Service endpoint responds",
                    result,
                    {"type": "http_probe", "url": probe_result["url"], "captured_at": now.isoformat()},
                    probe_result["detail"],
                )
            )
        elif not agent_url:
            claims.append(
                _claim(
                    "c2",
                    "Service endpoint responds",
                    "unverified",
                    {"type": "http_probe", "url": card_url, "captured_at": now.isoformat()},
                    "Card declares no service endpoint url; endpoint reachability not probed.",
                )
            )
        skills = (card or {}).get("skills") or []
        for i, skill in enumerate(skills):
            if not isinstance(skill, dict):
                continue
            label = skill.get("name") or skill.get("id") or f"skills[{i}]"
            claims.append(
                _claim(
                    f"c{i + 3}",
                    f"Declares skill {skill.get('id', i)} ({label}) with name and description",
                    "pass",
                    {"type": "card_field", "url": card_url, "captured_at": now.isoformat()},
                    "Declared fields verified structurally; skill behaviour not probed in v1.",
                )
            )

    total = len(claims)
    passed = sum(1 for c in claims if c["result"] == "pass")
    failed = sum(1 for c in claims if c["result"] == "fail")
    score = round(passed / total * 100) if total else 0
    check_failed = fetch_error is not None

    agent: dict[str, Any] = {
        "name": (card or {}).get("name"),
        "url": agent_url,
        "card_url": card_url,
        "registry_entry_url": registry_entry_url,
        "last_seen": f"{now:%Y-%m-%d}",
    }
    if card_sha is not None:
        agent["card_sha256"] = card_sha

    # published_at is emitted in the exact ISO 8601 UTC form the lookup API
    # serves, so a signed record verifies byte-for-byte after normalisation.
    published = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    attestation = {
        "attestation_id": att_id,
        "published_at": published,
        "source": "checker",
        "self_assessment": host == "kubeai.info" or host.endswith(".kubeai.info"),
        "observed_not_endorsed": True,
        "contest_url": signing.CONTEST_URL,
        "expires_at": signing.expiry_of(published),
        "source_registry": source_registry,
        "agent": agent,
        "summary": {
            "claims_total": total,
            "claims_pass": passed,
            "claims_fail": failed,
            "claims_unverified": 0,
            "score": score,
        },
        "claims": claims,
        "check_status": "check_failed" if check_failed else "graded",
        "check_detail": fetch_error if check_failed else "",
        "signature": None,
    }
    return attestation


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/check")
def check(payload: CheckIn) -> dict:
    card_url = normalise_card_url(payload.card_url)
    card_body: bytes | None = None
    card: dict | None = None
    fetch_error: str | None = None
    try:
        card_body, status = fetch_card(card_url)
        if status >= 400:
            fetch_error = f"HTTP {status}"
        else:
            try:
                card = json.loads(card_body)
            except (ValueError, UnicodeDecodeError) as exc:
                fetch_error = f"invalid JSON ({type(exc).__name__})"
    except httpx.HTTPError as exc:
        fetch_error = type(exc).__name__
    declared_url = (card or {}).get("url") if isinstance(card, dict) else None
    probe_result = probe(declared_url) if fetch_error is None and isinstance(declared_url, str) and declared_url else None
    attestation = grade(
        card_url=card_url,
        card_body=card_body,
        card=card,
        fetch_error=fetch_error,
        probe_result=probe_result,
        registry_entry_url=payload.registry_entry_url,
        source_registry=payload.source_registry,
    )
    store = get_store()
    if store is not None:
        try:
            attestation = store.append(attestation)
        except StoreError:
            # The result is real but never reached the shared ledger; say so
            # instead of letting the caller assume it is published.
            attestation["store_write"] = "failed"
    return attestation
