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
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel
from fastapi.responses import JSONResponse

try:
    from . import signing  # package context: the container runs api.main:app
except ImportError:  # flat context: the test suite imports main from api/
    import signing

LEDGER_PATH = Path(os.environ.get("LEDGER_PATH", "data/attestations.json"))

# Live ledger shared with the checker (Hark's M2b loop-close, 7 Dec). The
# checker writes each /check result to this GCS object; the API reads it
# with a small TTL cache so /v1/verification picks a fresh check up within
# a minute without a bucket read on every request. Any read failure falls
# back to the bundled repo ledger and is retried after the TTL: a failed
# read is never cached as a result.
LEDGER_GCS_BUCKET = os.environ.get("LEDGER_GCS_BUCKET")
LEDGER_GCS_OBJECT = os.environ.get("LEDGER_GCS_OBJECT", "attestations.json")
LEDGER_GCS_TTL_SECONDS = 15.0
_GCS_LEDGER_CACHE: dict[str, tuple[float, dict]] = {}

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
    version="0.4.0",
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


def _gcs_ledger() -> dict | None:
    if not LEDGER_GCS_BUCKET:
        return None
    stamp = time.time()
    cached = _GCS_LEDGER_CACHE.get("ledger")
    if cached and stamp - cached[0] < LEDGER_GCS_TTL_SECONDS:
        return cached[1]
    try:
        from google.cloud import storage

        body = (
            storage.Client()
            .bucket(LEDGER_GCS_BUCKET)
            .blob(LEDGER_GCS_OBJECT)
            .download_as_bytes()
        )
        data = json.loads(body)
        if not isinstance(data.get("attestations"), list):
            return None
    except Exception:
        return None
    _GCS_LEDGER_CACHE["ledger"] = (stamp, data)
    return data


def ledger() -> dict:
    try:
        live = _gcs_ledger()
    except Exception:
        live = None
    if live is not None:
        return live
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
    "created_at",
    "updated_at",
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


@app.get("/.well-known/jwks.json")
def jwks_endpoint():
    """The public half of the signing key (spec v0.4 section 4.6).

    404 while no signing key is configured, so a deploy is safe before
    the secret exists and verifiers never meet an empty key set.
    """
    doc = signing.jwks()
    if doc is None:
        raise ApiError(404, "not_found", "No signing key is configured.")
    return JSONResponse(content=doc, headers={"Cache-Control": "public, max-age=300"})


@app.get("/health")
def health():
    return _normalise_time_fields({
        "ok": True,
        "ledger_generated_at": ledger().get("generated_at"),
        "ledger_source": "gcs" if _gcs_ledger() is not None else "file",
    })


def _fresh_checks_last_30d(atts: list) -> int:
    """On-demand checker results (source: checker) inside 30 days.

    Batch-imported ledger history is not a fresh check, so only records the
    checker wrote to the shared store count (Hark's loop-close, 7 Dec).
    """
    cutoff = (_now() - timedelta(days=30)).isoformat()
    return sum(
        1
        for a in atts
        if a.get("source") == "checker" and (a.get("published_at") or "") >= cutoff
    )


def _card_url_of(att: dict) -> str | None:
    card = (att.get("agent") or {}).get("card_url") or att.get("card_url")
    return card or None


def _latest_by_card(atts: list) -> list:
    """One record per distinct card_url: the latest attestation for each card.

    Re-checks append a new row for the same card, so raw rows would count the
    same card twice in coverage. cards_total and the per-registry counts use
    the latest attestation per card; the full history stays in the ledger
    (Hark, 9 Dec).
    """
    latest: dict[str, dict] = {}
    for a in atts:
        card = _card_url_of(a)
        if not card:
            continue
        current = latest.get(card)
        if current is None or (a.get("published_at") or "", a.get("attestation_id") or "") >= (
            current.get("published_at") or "",
            current.get("attestation_id") or "",
        ):
            latest[card] = a
    return list(latest.values())


@app.get("/v1/coverage")
def coverage():
    reals = real_attestations()
    cards = _latest_by_card(reals)
    registries = Counter(a.get("source_registry") or "unknown" for a in cards)
    published = [a.get("published_at") for a in cards if a.get("published_at")]
    return _normalise_time_fields({
        "ledger_generated_at": ledger().get("generated_at"),
        "registries": [
            {"registry": name, "cards": count} for name, count in sorted(registries.items())
        ],
        "cards_total": len(cards),
        "fresh_checks_last_30d": _fresh_checks_last_30d(reals),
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
            if att.get("signature") is None:
                # Pre-M2c records stay readable, unsigned, never backfilled
                # (Hark's M2c build order); signed records serve as stored.
                att = _augment_unsigned(att)
            return _normalise_time_fields(att)
    raise ApiError(404, "not_found", "Unknown attestation id.")


def _augment_unsigned(att: dict) -> dict:
    """Derived verdict fields for a record that predates signing."""
    out = dict(att)
    out.setdefault("observed_not_endorsed", True)
    out.setdefault("contest_url", signing.CONTEST_URL)
    if "expires_at" not in out:
        out["expires_at"] = signing.expiry_of(out.get("published_at"))
    out["signature"] = out.get("signature")
    return out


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
        "contest_url": signing.CONTEST_URL,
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
    verdict = {
        "card_url": card_url,
        "status": "checked",
        "source": "ledger",
        "attestation_id": att.get("attestation_id"),
        "attestation_url": ATTESTATION_URL_BASE + str(att.get("attestation_id")),
        "signature": att.get("signature"),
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
        "observed_not_endorsed": True,
        "expires_at": signing.expiry_of(checked_at),
        "contest_url": signing.CONTEST_URL,
        "definition": DEFINITION_URL,
        "human_test_request_url": HUMAN_TEST_REQUEST_URL,
    }
    # A completed human-test request links its attestation to the card it
    # tested (Hark's M2c addition): when that attestation is a real,
    # human-checked record, the card's verdict is human tested even if its
    # newest attestation is automated-only. A specimen link changes nothing.
    if verdict["assurance_level"] != "human_tested" and card_url in _human_tested_cards():
        verdict["human_tested"] = True
        verdict["assurance_level"] = "human_tested"
    return verdict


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


def _human_tested_cards() -> set:
    """Cards whose verdict a completed human-test request upgrades.

    A completed request's attestation_id resolves to a real (non-specimen)
    attestation carrying human-type checks; the cache turns over with the
    ledger's TTL so a fresh link is visible within the same minute.
    """
    stamp = time.time()
    cached = _HT_UPGRADE_CACHE.get("cards")
    if cached and stamp - cached[0] < LEDGER_GCS_TTL_SECONDS:
        return cached[1]
    _, state = _ht_store()
    by_id = {a.get("attestation_id"): a for a in ledger().get("attestations", [])}
    cards: set = set()
    for record in state.get("requests", []):
        if record.get("status") != "completed":
            continue
        linked = by_id.get(record.get("attestation_id"))
        if linked is None or is_specimen(linked):
            continue
        if not any(c.get("check_type") == "human" for c in linked.get("claims") or []):
            continue
        card = (linked.get("agent") or {}).get("card_url")
        if card:
            try:
                cards.add(normalise_card_url(card, resolve_to_well_known=False))
            except (ApiError, ValueError):
                continue
    _HT_UPGRADE_CACHE["cards"] = (stamp, cards)
    return cards


_HT_UPGRADE_CACHE: dict[str, tuple[float, set]] = {}


# ---- M5: human testing on demand, o11 door (spec v0.4 section 4.5) ----

HT_STATUSES = ("received", "quoted", "accepted", "declined", "scheduled", "completed")
HT_OPEN_STATUSES = {"received", "quoted", "accepted", "scheduled"}
HT_OPEN_LIMIT = 5
HT_QUOTES_INBOX = os.environ.get("HT_QUOTES_INBOX", "quotes@kubeai.info")
HT_FROM_EMAIL = os.environ.get("HT_FROM_EMAIL", "quotes@kubeai.info")
RESEND_URL = "https://api.resend.com/emails"


class HumanTestIn(BaseModel):
    """POST /v1/human-tests body (spec v0.4 section 4.5). No price field exists."""

    card_url: str
    claims: list[str] = []
    deadline: str | None = None
    contact: str


def _ht_store() -> tuple[str, dict]:
    """Read the human-test request store.

    Cloud Run persists to a GCS object (ADC, HT_STORE_GCS_BUCKET); without the
    bucket env a JSON file is used (dev and tests). Returns (mode, state).
    """
    bucket = os.environ.get("HT_STORE_GCS_BUCKET")
    if bucket:
        from google.cloud import storage  # imported lazily; ADC on Cloud Run

        blob = storage.Client().bucket(bucket).blob(os.environ.get("HT_STORE_GCS_OBJECT", "human-tests.json"))
        try:
            return "gcs", json.loads(blob.download_as_text())
        except Exception:
            return "gcs", {"requests": []}
    path = Path(os.environ.get("HT_STORE_PATH", "data/human-tests.json"))
    try:
        return "file", json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "file", {"requests": []}


def _ht_store_save(mode: str, state: dict) -> None:
    bucket = os.environ.get("HT_STORE_GCS_BUCKET")
    payload = json.dumps(state, indent=1)
    if bucket and mode == "gcs":
        from google.cloud import storage

        blob = storage.Client().bucket(bucket).blob(os.environ.get("HT_STORE_GCS_OBJECT", "human-tests.json"))
        blob.upload_from_string(payload, content_type="application/json")
        return
    Path(os.environ.get("HT_STORE_PATH", "data/human-tests.json")).write_text(payload, encoding="utf-8")


def _ht_next_request_id(state: dict) -> str:
    year = datetime.now(timezone.utc).year
    used = [r["request_id"] for r in state.get("requests", []) if str(r["request_id"]).startswith(f"ht-{year}-")]
    n = max((int(x.rsplit("-", 1)[-1]) for x in used), default=0) + 1
    return f"ht-{year}-{n:04d}"


def _ht_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ht_send_email(to: str, subject: str, text: str) -> str:
    """Deliver via Resend; when no API key is configured the send is queued,
    never silently dropped (the store records the outcome)."""
    key = os.environ.get("RESEND_API_KEY")
    if not key:
        return "queued:no_api_key"
    try:
        response = httpx.post(
            RESEND_URL,
            json={"from": HT_FROM_EMAIL, "to": [to], "subject": subject, "text": text},
            headers={"Authorization": f"Bearer {key}"},
            timeout=10.0,
        )
    except Exception:
        return "queued:send_failed"
    return "sent" if response.status_code in (200, 202) else f"queued:resend_{response.status_code}"


def _ht_request_email(record: dict) -> str:
    lines = [
        "New human-testing request.",
        "",
        f"request_id: {record['request_id']}",
        f"card_url: {record['card_url']}",
        f"contact: {record['contact']}",
        f"deadline: {record.get('deadline') or 'not given'}",
        "claims:",
    ]
    lines += [f"- {c}" for c in (record.get("claims") or ["none supplied"])]
    return "\n".join(lines)


def _verify_admin_token(token: str, audience: str):
    """Verify a Google-signed ID token (service-account caller, in code per the
    work order: the service skips the Cloud Run invoker check, so the admin
    route is protected here, not by IAM)."""
    import jwt  # PyJWT, lazy

    jwks = jwt.PyJWKClient("https://www.googleapis.com/oauth2/v3/certs")
    signing_key = jwks.get_signing_key_from_jwt(token)
    return jwt.decode(token, signing_key.key, algorithms=["RS256"], audience=audience)


def _ht_require_admin(request: Request) -> None:
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token:
        raise ApiError(401, "unauthorized", "Admin route requires a service-account ID token.")
    invoker = os.environ.get("ADMIN_INVOKER_EMAIL")
    if not invoker:
        raise ApiError(401, "admin_not_configured", "ADMIN_INVOKER_EMAIL is not configured.")
    audience = os.environ.get("ADMIN_AUDIENCE") or f"{request.url.scheme}://{request.url.netloc}"
    try:
        claims = _verify_admin_token(token, audience)
    except Exception as exc:  # temporary debug: surface the real cause, revert after
        print(f"admin token verify failed: {type(exc).__name__}: {exc}", flush=True)
        raise ApiError(401, "unauthorized", f"ID token failed verification: {type(exc).__name__}: {exc}")
    if claims.get("email") != invoker or not claims.get("email_verified", True):
        raise ApiError(401, "unauthorized", "ID token is not the admin invoker.")


@app.post("/v1/human-tests", status_code=201)
def create_human_test(body: HumanTestIn):
    card_url = normalise_card_url(body.card_url, resolve_to_well_known=False)
    parts = urlsplit(card_url)
    if parts.scheme != "https":
        raise ApiError(400, "invalid_request", "card_url must be https.")
    contact = body.contact.strip().lower()
    if "@" not in contact or " " in contact:
        raise ApiError(400, "invalid_request", "contact must be an email address.")
    # A card whose check_failed is still accepted: no card fetch here by design.
    mode, state = _ht_store()
    existing = state.get("requests", [])
    if sum(1 for r in existing if r.get("contact") == contact and r.get("status") in HT_OPEN_STATUSES) >= HT_OPEN_LIMIT:
        raise ApiError(429, "too_many_open_requests", f"At most {HT_OPEN_LIMIT} open requests per caller.")
    record = {
        "request_id": _ht_next_request_id(state),
        "created_at": _ht_now_iso(),
        "updated_at": _ht_now_iso(),
        "card_url": card_url,
        "claims": list(body.claims or []),
        "deadline": (body.deadline or "").strip() or None,
        "contact": contact,
        "status": "received",
        "history": [{"at": _ht_now_iso(), "status": "received", "by": "api"}],
        "email_to_quotes": None,
        "attestation_id": None,
    }
    existing.append(record)
    state["requests"] = existing
    _ht_store_save(mode, state)
    record["email_to_quotes"] = _ht_send_email(
        HT_QUOTES_INBOX,
        f"Human-testing request {record['request_id']}",
        _ht_request_email(record),
    )
    _ht_store_save(mode, state)
    return {"request_id": record["request_id"], "status": record["status"]}


@app.get("/v1/human-tests/{request_id}")
def get_human_test(request_id: str):
    _, state = _ht_store()
    for record in state.get("requests", []):
        if record.get("request_id") == request_id:
            out = {
                "request_id": record["request_id"],
                "status": record["status"],
                "created_at": record.get("created_at"),
            }
            if record["status"] == "completed":
                out["attestation_id"] = record.get("attestation_id")
            return out
    raise ApiError(404, "not_found", "Unknown human-test request id.")


@app.post("/v1/admin/human-tests/{request_id}/status")
async def admin_set_status(request_id: str, request: Request):
    _ht_require_admin(request)
    try:
        payload = await request.json()
    except Exception:
        raise ApiError(400, "invalid_request", "Body must be JSON.")
    status = str(payload.get("status") or "")
    if status not in HT_STATUSES:
        raise ApiError(400, "invalid_request", f"status must be one of: {', '.join(HT_STATUSES)}.")
    quote_url = (str(payload.get("quote_url") or "").strip() or None)
    if status == "quoted" and not quote_url:
        raise ApiError(400, "invalid_request", "quoted needs quote_url.")
    attestation_id = (str(payload.get("attestation_id") or "").strip() or None)
    if status == "completed" and not attestation_id:
        raise ApiError(400, "invalid_request", "completed needs attestation_id.")
    mode, state = _ht_store()
    for record in state.get("requests", []):
        if record.get("request_id") != request_id:
            continue
        stamp = _ht_now_iso()
        record["status"] = status
        record["updated_at"] = stamp
        record.setdefault("history", []).append({"at": stamp, "status": status, "by": "admin"})
        if quote_url:
            record["quote_url"] = quote_url
        if attestation_id:
            record["attestation_id"] = attestation_id
        _ht_store_save(mode, state)
        # The quote goes to the caller's human by email; a link, never a price.
        if status == "quoted":
            record["email_to_contact"] = _ht_send_email(
                record["contact"],
                f"Your human-testing request {record['request_id']}: quoted",
                "Your human-testing request has been quoted. "
                f"Quote and next steps: {quote_url}\n"
                f"Request reference: {record['request_id']}",
            )
        if status == "completed":
            record["email_to_contact"] = _ht_send_email(
                record["contact"],
                f"Human testing complete for {record['request_id']}",
                "Human testing for your request is complete. "
                f"Attestation: {ATTESTATION_URL_BASE}{attestation_id}",
            )
        _ht_store_save(mode, state)
        return _normalise_time_fields({
            "request_id": record["request_id"],
            "status": record["status"],
            "updated_at": stamp,
            "attestation_id": record.get("attestation_id"),
        })
    raise ApiError(404, "not_found", "Unknown human-test request id.")


# ---- Scheduler sweep proxy (Hark's 17 Dec brief: one route, weekly job plus manual) ----

CHECKER_URL = os.environ.get("CHECKER_URL", "").rstrip("/")
SWEEP_TRIGGER_EMAILS = os.environ.get("SWEEP_TRIGGER_EMAILS", "")
SWEEP_PROXY_TIMEOUT = float(os.environ.get("SWEEP_PROXY_TIMEOUT", "880"))
SWEEP_DEFAULT_MAX_CARDS = int(os.environ.get("SWEEP_DEFAULT_MAX_CARDS", "40"))
SWEEP_DEFAULT_MAX_AGE_DAYS = int(os.environ.get("SWEEP_DEFAULT_MAX_AGE_DAYS", "7"))


class SweepIn(BaseModel):
    """POST /internal/sweep body. Empty body runs the weekly defaults."""

    max_cards: int | None = None
    max_age_days: int | None = None


def _allowed_sweep_callers() -> set:
    """Emails of the service accounts allowed to trigger the sweep.

    Both triggers authenticate with a Google ID token whose email claim must
    be in this allowlist: the Cloud Scheduler job (compute service account)
    and the manual GitHub Actions trigger (deploy service account).
    """
    return {e.strip().lower() for e in SWEEP_TRIGGER_EMAILS.split(",") if e.strip()}


def _checker_id_token(audience: str) -> str:
    """ID token for the API's own service account, used to invoke the checker."""
    import google.auth.transport.requests  # lazy; ADC on Cloud Run

    credentials, project = google.auth.default()
    auth_req = google.auth.transport.requests.Request()
    credentials.refresh(auth_req)
    token = google.auth.transport.requests._helpers._apply_auth_header
    # google-auth's id_token helper keeps this off the stable surface, so mint
    # the token through the metadata-consistent path:
    import google.oauth2.id_token as _id_token

    return _id_token.fetch_id_token(auth_req, audience)


def _sweep_failure_alert(kind: str, detail: str, result=None) -> None:
    """Email quotes@kubeai.info on any sweep failure (Hark's alert rule)."""
    lines = [f"Assurance sweep failure ({kind}).", ""]
    if result is not None:
        lines.append(f"checker result: {json.dumps(result, sort_keys=True)}")
    lines.append(f"detail: {detail}")
    outcome = _ht_send_email(
        HT_QUOTES_INBOX,
        f"Assurance sweep failure: {kind}",
        "\n".join(lines),
    )
    print(f"sweep failure alert ({kind}): {outcome}", flush=True)


@app.post("/internal/sweep")
async def internal_sweep(body: SweepIn | None = None, request: Request = None):
    """Trigger the weekly sweep through the checker (scheduler + manual route).

    Auth mirrors the admin route: a Google-signed ID token whose email is in
    SWEEP_TRIGGER_EMAILS (the compute service account for the weekly Cloud
    Scheduler job, the deploy service account for the manual trigger).
    The sweep itself proxies to the checker's /sweep so all sweep traffic
    (scheduled and manual) follows one path, then alerts quotes@kubeai.info
    when anything fails: checker unreachable, checker error, or store writes.
    """
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token:
        raise ApiError(401, "unauthorized", "Sweep trigger requires a service-account ID token.")
    allowed = _allowed_sweep_callers()
    if not allowed:
        raise ApiError(503, "sweep_not_configured", "SWEEP_TRIGGER_EMAILS is not configured.")
    if not CHECKER_URL:
        raise ApiError(503, "checker_not_configured", "CHECKER_URL is not configured.")
    audience = os.environ.get("ADMIN_AUDIENCE") or f"{request.url.scheme}://{request.url.netloc}"
    try:
        claims = _verify_admin_token(token, audience)
    except Exception as exc:
        print(f"sweep token verify failed: {type(exc).__name__}: {exc}", flush=True)
        raise ApiError(401, "unauthorized", f"ID token failed verification: {type(exc).__name__}: {exc}")
    caller = str(claims.get("email") or "").lower()
    if caller not in allowed or not claims.get("email_verified", True):
        raise ApiError(401, "unauthorized", "ID token is not a sweep trigger account.")
    payload = body or SweepIn()
    max_cards = int(payload.max_cards or SWEEP_DEFAULT_MAX_CARDS)
    max_age_days = int(payload.max_age_days if payload.max_age_days is not None else SWEEP_DEFAULT_MAX_AGE_DAYS)
    try:
        response = httpx.post(
            f"{CHECKER_URL}/sweep",
            json={"max_cards": max_cards, "max_age_days": max_age_days},
            headers={"Authorization": f"Bearer {_checker_id_token(CHECKER_URL)}"},
            timeout=SWEEP_PROXY_TIMEOUT,
        )
    except Exception as exc:
        detail = f"checker unreachable: {type(exc).__name__}: {exc}"
        _sweep_failure_alert("checker unreachable", detail)
        raise ApiError(502, "checker_unreachable", "The checker could not be reached for the sweep.")
    if response.status_code != 200:
        detail = f"checker /sweep answered {response.status_code}: {response.text[:500]}"
        _sweep_failure_alert("checker error", detail)
        raise ApiError(502, "checker_error", f"The checker answered {response.status_code} for the sweep.")
    try:
        result = response.json()
    except ValueError:
        detail = "checker /sweep answered 200 with a non-JSON body"
        _sweep_failure_alert("checker error", detail)
        raise ApiError(502, "checker_error", "The checker answered a non-JSON body for the sweep.")
    failed = int(result.get("store_write_failed") or 0)
    if failed:
        _sweep_failure_alert(
            "store write failures",
            f"store_write_failed={failed} of checked={result.get('checked')}",
            result,
        )
    print(
        f"sweep via scheduler route: requested={result.get('requested')} checked={result.get('checked')} "
        f"pass={result.get('pass')} fail={result.get('fail')} unreachable={result.get('unreachable')} "
        f"store_write_failed={failed} by={caller}",
        flush=True,
    )
    return _normalise_time_fields(result)
