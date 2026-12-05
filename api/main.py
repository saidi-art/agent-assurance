"""KubeAI Agent Assurance lookup API - M1 skeleton + M2 cached lookup.

Serves the published attestation ledger (data/attestations.json) as JSON.
Fixed rules (approved spec v0.3, section 1):
- No price appears in any response body.
- no_record-style absences are successful answers, never errors (404 only for
  an unknown attestation id, per spec 4.2).
- Specimen attestations are excluded from every count and every lookup.
"""

import hashlib
import json
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

LEDGER_PATH = Path(os.environ.get("LEDGER_PATH", "data/attestations.json"))

# M2 constants (spec v0.3, sections 3 and 4.1)
WELL_KNOWN_PATH = "/.well-known/agent-card.json"
ATTESTATION_URL_BASE = "https://assurance.kubeai.info/attestations/"
DEFINITION_URL = "https://assurance.kubeai.info/how-it-works#what-verified-means"
HUMAN_TEST_REQUEST_URL = (
    "https://assurance.kubeai.info/contact"
    "?utm_source=assurance&utm_medium=api&utm_campaign=o11"
)
STALE_AFTER_DAYS = 14
CHECK_STRENGTH = {"automated": 1, "behavior": 2, "human": 3}
LEVEL_BY_STRENGTH = {1: "automated", 2: "behavior_tested", 3: "human_tested"}
LEVEL_NONE = "none"
CARD_SHA_TTL_SECONDS = 3600.0
LIVE_CARD_TIMEOUT_SECONDS = 2.0
_CARD_SHA_CACHE = {}

app = FastAPI(
    title="KubeAI Agent Assurance API",
    version="0.2.0",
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


def _now() -> datetime:
    return datetime.now(timezone.utc)


# Every time field the API emits (5 Dec work order: ISO 8601 UTC only).
TIME_FIELDS = {
    "ledger_generated_at",
    "checked_at",
    "newest_attestation",
    "oldest_attestation",
    "expires_at",
    "published_at",
}
# Display strings of the form "Sat 2026-11-21 7:06 PM CET (UTC+01:00)" are
# parsed, not passed through, so a caller never sees one.
_DISPLAY_TS = re.compile(
    r"^(?P<body>[A-Za-z]{3}\s+\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}(?::\d{2})?\s+(?:AM|PM))"
    r"(?:\s+[^)]+?)?\s*\(UTC(?P<sign>[+-])(?P<oh>\d{2}):(?P<om>\d{2})\)$"
)


def _iso_utc(value):
    """Emit a time field as ISO 8601 UTC ("2026-11-21T18:06:00Z").

    The ledger holds ISO already; anything that still parses (including a
    display string) is normalised. Unparseable input is passed through
    unchanged, where the API's ISO guard test fails the build.
    """
    if value is None:
        return None
    text = str(value).strip()
    parsed = None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        match = _DISPLAY_TS.match(text)
        if match:
            try:
                parsed = datetime.strptime(match.group("body"), "%a %Y-%m-%d %I:%M %p")
                offset = timedelta(hours=int(match.group("oh")), minutes=int(match.group("om")))
                sign = -1 if match.group("sign") == "-" else 1
                parsed = parsed.replace(tzinfo=timezone(sign * offset))
            except ValueError:
                parsed = None
    if parsed is None:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalise_time_fields(value):
    """Walk a response body and emit every known time field as ISO 8601 UTC."""
    if isinstance(value, dict):
        return {
            key: _iso_utc(item) if key in TIME_FIELDS and item is not None else _normalise_time_fields(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_normalise_time_fields(item) for item in value]
    return value


@app.get("/health")
def health():
    return _normalise_time_fields({"ok": True, "ledger_generated_at": ledger().get("generated_at")})


@app.get("/v1/coverage")
def coverage():
    reals = real_attestations()
    registries = Counter(a.get("source_registry") or "unknown" for a in reals)
    published = [a.get("published_at") for a in reals if a.get("published_at")]
    return _normalise_time_fields({
        "ledger_generated_at": ledger().get("generated_at"),
        "registries": [
            {"registry": name, "cards": count} for name, count in sorted(registries.items())
        ],
        "cards_total": len(reals),
        # No on-demand check store exists before M3, so the honest value is 0.
        "fresh_checks_last_30d": 0,
        "newest_attestation": _iso_max(published),
        "oldest_attestation": _iso_min(published),
    })


@app.get("/v1/attestations/{attestation_id}")
def attestation_detail(attestation_id: str):
    for att in ledger().get("attestations", []):
        if att.get("attestation_id") == attestation_id:
            if is_specimen(att):
                # Specimens are excluded from every lookup: treat as unknown.
                raise ApiError(404, "not_found", "Unknown attestation id.")
            return _normalise_time_fields(att)
    raise ApiError(404, "not_found", "Unknown attestation id.")


# ---- M2: cached verification lookup (spec v0.3 sections 3, 4.1, 7) ----


def normalise_card_url(raw, *, resolve_to_well_known=True):
    """Normalise a card URL or agent base URL toward the card identity key.

    Lower-case host, no trailing slash, no query, no fragment. A base URL
    resolves to its /.well-known/agent-card.json (spec section 3).
    resolve_to_well_known=False keeps a path that does not name the card file:
    the ledger records the real card location, which is the truth for keys.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ApiError(400, "invalid_url", "card_url is required and must be an http(s) URL.")
    try:
        parts = urlsplit(raw.strip())
        port = parts.port  # raises ValueError on an invalid port
    except ValueError:
        raise ApiError(400, "invalid_url", "card_url is not a valid URL.")
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ApiError(400, "invalid_url", "card_url must be an http(s) URL with a host.")
    host = parts.hostname.lower()
    netloc = host
    if port is not None and port not in (80, 443):
        netloc = f"{host}:{port}"
    path = parts.path or ""
    while path.endswith("/"):
        path = path[:-1]
    if not path.lower().endswith("agent-card.json") and resolve_to_well_known:
        path = path + WELL_KNOWN_PATH
    return urlunsplit((parts.scheme.lower(), netloc, path, "", ""))


def _lookup_keys(card_url: str) -> list:
    """Candidate identity keys for a caller-supplied URL: exact form, then well-known."""
    keys = []
    for resolve in (False, True):
        key = normalise_card_url(card_url, resolve_to_well_known=resolve)
        if key not in keys:
            keys.append(key)
    return keys


def _index() -> dict:
    """card identity key -> newest non-specimen attestation for it."""
    index = {}
    for att in ledger().get("attestations", []):
        if is_specimen(att):
            continue
        agent = att.get("agent") or {}
        card = agent.get("card_url")
        if not card:
            continue
        try:
            # Key 1: the card location exactly as the ledger records it.
            # Key 2: the origin's /.well-known/agent-card.json, so a base-URL
            # lookup resolves even when the card lives at a custom path.
            parts = urlsplit(card)
            origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
            keys = {
                normalise_card_url(card, resolve_to_well_known=False),
                normalise_card_url(origin, resolve_to_well_known=True),
            }
        except (ApiError, ValueError):
            continue
        for key in keys:
            current = index.get(key)
            if current is None or (att.get("published_at") or "") > (current.get("published_at") or ""):
                index[key] = att
    return index


def _check_type_counts(att: dict) -> dict:
    counts = Counter(
        c.get("check_type")
        for c in (att.get("claims") or [])
        if c.get("check_type") in CHECK_STRENGTH
    )
    return {t: int(counts.get(t, 0)) for t in ("automated", "behavior", "human")}


def _assurance_level(att: dict) -> str:
    """Weakest check type that covers every checked claim (spec section 3).

    A claim is checked when its result is pass or fail; unverified probes do
    not constrain the level. No checked claims at all returns none.
    """
    strengths = [
        CHECK_STRENGTH[c["check_type"]]
        for c in (att.get("claims") or [])
        if c.get("result") in ("pass", "fail") and c.get("check_type") in CHECK_STRENGTH
    ]
    if not strengths:
        return LEVEL_NONE
    return LEVEL_BY_STRENGTH[min(strengths)]


def _is_self_assessment(att: dict) -> bool:
    """KubeAI's own cards (kubeai.info and subdomains) are self-assessments."""
    host = urlsplit((att.get("agent") or {}).get("card_url") or "").hostname or ""
    return host == "kubeai.info" or host.endswith(".kubeai.info")


def _fetch_live_card_sha256(card_url: str):
    """sha256 of the live card body, cached an hour; None when not retrievable."""
    stamp = _now().timestamp()
    cached = _CARD_SHA_CACHE.get(card_url)
    if cached and stamp - cached[0] < CARD_SHA_TTL_SECONDS:
        return cached[1]
    try:
        response = httpx.get(
            card_url,
            timeout=LIVE_CARD_TIMEOUT_SECONDS,
            follow_redirects=True,
            headers={"user-agent": "kubeai-agent-assurance-lookup/0.2"},
        )
        if response.status_code != 200:
            return None
        digest = hashlib.sha256(response.content).hexdigest()
    except Exception:
        return None
    _CARD_SHA_CACHE[card_url] = (stamp, digest)
    return digest


def _card_changed_since_check(att: dict, card_url: str):
    """True/False when comparable, None when unknown (spec section 3).

    Unknown when the attestation predates recorded card hashes or the live
    card could not be fetched. A guess is never returned.
    """
    recorded = (att.get("agent") or {}).get("card_sha256")
    if not recorded:
        return None
    live = _fetch_live_card_sha256(card_url)
    if live is None:
        return None
    return live != str(recorded).strip().lower()


def _no_record(card_url: str) -> dict:
    return {
        "card_url": card_url,
        "status": "no_record",
        "source": None,
        "checked_at": None,
        "stale": None,
        "human_tested": False,
        "assurance_level": LEVEL_NONE,
        "definition": DEFINITION_URL,
        "human_test_request_url": HUMAN_TEST_REQUEST_URL,
    }


def _verdict(att: dict) -> dict:
    agent = att.get("agent") or {}
    card_url = normalise_card_url(agent.get("card_url"), resolve_to_well_known=False)
    checked_at = att.get("published_at")
    age_days = None
    stale = None
    if checked_at:
        try:
            checked = datetime.fromisoformat(str(checked_at).replace("Z", "+00:00"))
            if checked.tzinfo is None:
                checked = checked.replace(tzinfo=timezone.utc)
            age_days = max(0, int((_now() - checked).total_seconds() // 86400))
            stale = age_days > STALE_AFTER_DAYS
        except ValueError:
            pass
    summary_in = att.get("summary") or {}
    check_types = _check_type_counts(att)
    return {
        "card_url": card_url,
        "status": "checked",
        "source": "ledger",
        "attestation_id": att.get("attestation_id"),
        "attestation_url": ATTESTATION_URL_BASE + str(att.get("attestation_id")),
        "checked_at": checked_at,
        "age_days": age_days,
        "stale": stale,
        "summary": {
            key: int(summary_in.get(key) or 0)
            for key in ("claims_total", "claims_pass", "claims_fail", "claims_unverified")
        },
        "check_types": check_types,
        "human_tested": check_types["human"] > 0,
        "assurance_level": _assurance_level(att),
        "self_assessment": _is_self_assessment(att),
        "card_changed_since_check": _card_changed_since_check(att, card_url),
        "definition": DEFINITION_URL,
        "human_test_request_url": HUMAN_TEST_REQUEST_URL,
    }


@app.get("/v1/verification")
def verification(card_url: str = None, fresh: bool = False, check_id: str = None):
    # fresh=true and check_id polling arrive with M3 (spec section 4.1); until
    # then the checker is unavailable and only cached lookups run (spec: 503 is
    # the fresh=true-only error; cached lookups keep working).
    if fresh:
        raise ApiError(503, "checker_unavailable", "Fresh checks are not live yet; cached lookups work today.")
    if check_id:
        raise ApiError(400, "invalid_request", "check_id polling is not live yet; look up by card_url.")
    index = _index()
    keys = _lookup_keys(card_url if card_url is not None else "")
    for key in keys:
        att = index.get(key)
        if att is not None:
            return _normalise_time_fields(_verdict(att))
    return _normalise_time_fields(_no_record(keys[0]))
