#!/usr/bin/env python3
"""Verify a signed KubeAI Agent Assurance attestation against a JWKS.

Usage:
  python3 tools/verify.py RECORD.json [--jwks URL_OR_FILE] [--quiet]

RECORD.json is a file holding one attestation record exactly as the API
serves it (/v1/attestations/{id}); pass - to read it from stdin. --jwks
takes an https URL or a local file and defaults to the live site JWKS at
https://assurance.kubeai.info/.well-known/jwks.json.

Exit codes:
  0  valid detached-JWS signature over the canonical payload
  1  invalid: tampered record or unknown signing key
  2  unsigned record (predates M2c signing, or the checker had no key)
  3  could not read the record or load the JWKS

Requires the `cryptography` package (pip install cryptography). The
signing logic is the canonical checker/signing.py module.
"""

import argparse
import base64
import json
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checker"))
import signing  # noqa: E402  (the canonical implementation, shared with the services)

DEFAULT_JWKS = "https://assurance.kubeai.info/.well-known/jwks.json"


def load_jwks(source: str) -> dict:
    if source.startswith(("http://", "https://")):
        with urllib.request.urlopen(source, timeout=10) as handle:
            return json.load(handle)
    return json.loads(Path(source).read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify a signed assurance attestation against a JWKS.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("record", help="path to the attestation record JSON, or - for stdin")
    parser.add_argument("--jwks", default=DEFAULT_JWKS, help="JWKS URL or local file")
    parser.add_argument("--quiet", action="store_true", help="print nothing on success")
    args = parser.parse_args()

    try:
        text = sys.stdin.read() if args.record == "-" else Path(args.record).read_text(encoding="utf-8")
        record = json.loads(text)
        if not isinstance(record, dict):
            raise ValueError("record is not a JSON object")
    except (OSError, ValueError) as exc:
        print(f"could not read the record: {exc}", file=sys.stderr)
        return 3
    try:
        jwks = load_jwks(args.jwks)
    except Exception as exc:
        print(f"could not load the JWKS: {exc}", file=sys.stderr)
        return 3

    if not record.get("signature"):
        print("UNSIGNED: no signature on this record (predates M2c signing, or no checker key).")
        return 2
    ok, reason = signing.verify_record(record, jwks)
    if not ok:
        print(f"INVALID: {reason}")
        return 1
    if not args.quiet:
        header_b64 = record["signature"].partition("..")[0]
        kid = json.loads(base64.urlsafe_b64decode(header_b64 + "=" * (-len(header_b64) % 4))).get("kid")
        print(f"VALID: {record.get('attestation_id')} verifies against kid {kid} in the supplied JWKS.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
