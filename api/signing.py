"""Ed25519 detached-JWS signing for KubeAI Agent Assurance (M2c).

One canonical implementation lives here and is copied byte-for-byte to
api/signing.py; a test in each suite fails when the two copies drift
(Hark's M2c build order, 7 Dec 2026).

Design:
- The Ed25519 private key arrives as PEM in the SIGNING_PRIVATE_KEY env
  var (secret-backed on Cloud Run). With no key the module degrades:
  records sign as signature None and the JWKS endpoint stays 404, so a
  deploy is safe before the secret exists.
- Payload: the attestation record without its "signature" field,
  serialised as RFC 8785 (JCS) canonical JSON, UTF-8. Floats are
  rejected: RFC 8785 serialises numbers with ECMAScript semantics and
  the records signed here carry none.
- Signature: detached JWS compact serialisation over that payload,
  header {"alg": "EdDSA", "b64": false, "crit": ["b64"], "kid": ...}
  stored as "HEADER..SIGNATURE" (empty middle segment).
- kid is derived from the public key (first 16 hex chars of its
  SHA-256), so both services computing it from the same key agree
  with no extra configuration.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone

ENV_VAR = "SIGNING_PRIVATE_KEY"
CONTEST_URL = "mailto:corrections@kubeai.info"
STALE_AFTER_DAYS = 14

_private_key_cache: object | None = None
_private_key_loaded = False


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _pad(value: str) -> bytes:
    return value + "=" * (-len(value) % 4)


def canonicalize(value) -> bytes:
    """RFC 8785 (JCS) canonical JSON, UTF-8, for the types the ledger holds."""
    return _canon(value).encode("utf-8")


def _canon(value) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        raise ValueError("floats are not canonicalisable here; records must not carry floats")
    if isinstance(value, list):
        return "[" + ",".join(_canon(item) for item in value) + "]"
    if isinstance(value, dict):
        # RFC 8785 orders member names by their UTF-16 code units.
        items = sorted(value.items(), key=lambda kv: kv[0].encode("utf-16-be"))
        return "{" + ",".join(
            json.dumps(key, ensure_ascii=False) + ":" + _canon(item) for key, item in items
        ) + "}"
    raise TypeError(f"cannot canonicalise {type(value).__name__}")


def _load_key():
    """Ed25519PrivateKey from SIGNING_PRIVATE_KEY, or None when unset/invalid."""
    global _private_key_cache, _private_key_loaded
    if not _private_key_loaded:
        _private_key_loaded = True
        pem = os.environ.get(ENV_VAR)
        if pem:
            try:
                from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
                from cryptography.hazmat.primitives.serialization import load_pem_private_key

                key = load_pem_private_key(pem.encode("utf-8"), password=None)
                if isinstance(key, Ed25519PrivateKey):
                    _private_key_cache = key
            except Exception:
                _private_key_cache = None
    return _private_key_cache


def reset_key_cache() -> None:
    """Forget the cached key (tests)."""
    global _private_key_cache, _private_key_loaded
    _private_key_cache = None
    _private_key_loaded = False


def key_id(key) -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    assert isinstance(key, Ed25519PrivateKey)
    pub = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return "ed25519-" + hashlib.sha256(pub).hexdigest()[:16]


def public_jwk(key) -> dict:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    pub = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return {"kty": "OKP", "crv": "Ed25519", "x": _b64url(pub), "kid": key_id(key)}


def jwks():
    """The JWKS document, or None when no signing key is configured."""
    key = _load_key()
    if key is None:
        return None
    return {"keys": [public_jwk(key)]}


def jws_header(key) -> dict:
    return {"alg": "EdDSA", "b64": False, "crit": ["b64"], "kid": key_id(key)}


def sign_record(record: dict) -> dict:
    """Return a copy of the record with its detached-JWS signature set.

    With no key configured the copy carries signature None: a deploy is
    safe before the secret exists and old records stay unsigned.
    """
    out = dict(record)
    key = _load_key()
    if key is None:
        out["signature"] = None
        return out
    payload = {name: item for name, item in record.items() if name != "signature"}
    header_b64 = _b64url(canonicalize(jws_header(key)))
    signing_input = header_b64.encode("ascii") + b"." + canonicalize(payload)
    signature = key.sign(signing_input)
    out["signature"] = header_b64 + ".." + _b64url(signature)
    return out


def verify_record(record: dict, jwks_doc: dict | None) -> tuple[bool, str]:
    """(ok, reason) for a signed record against a JWKS document."""
    signature = record.get("signature")
    if not signature:
        return False, "unsigned"
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:  # pragma: no cover - the requirements always carry it
        return False, "cryptography is not installed"
    try:
        header_b64, _, sig_b64 = str(signature).partition("..")
        header = json.loads(base64.urlsafe_b64decode(_pad(header_b64)))
        if header.get("alg") != "EdDSA" or header.get("b64") is not False:
            return False, "unsupported JWS header"
        public_key = None
        for jwk in (jwks_doc or {}).get("keys", []):
            if jwk.get("kid") == header.get("kid") and jwk.get("kty") == "OKP" and jwk.get("crv") == "Ed25519":
                public_key = Ed25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(_pad(jwk["x"])))
                break
        if public_key is None:
            return False, "unknown kid"
        payload = {name: item for name, item in record.items() if name != "signature"}
        signing_input = header_b64.encode("ascii") + b"." + canonicalize(payload)
        public_key.verify(base64.urlsafe_b64decode(_pad(sig_b64)), signing_input)
    except InvalidSignature:
        return False, "signature does not verify against the payload"
    except Exception as exc:
        return False, f"malformed signature: {type(exc).__name__}"
    return True, "valid"


def expiry_of(checked_at) -> str | None:
    """checked_at + STALE_AFTER_DAYS days as ISO 8601 UTC ("...Z"), or None.

    The API's time-field normaliser emits exactly this format, so a value
    written here survives serving unchanged.
    """
    if not checked_at:
        return None
    try:
        checked = datetime.fromisoformat(str(checked_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=timezone.utc)
    return (checked + timedelta(days=STALE_AFTER_DAYS)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
