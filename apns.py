"""apns.py — Apple Push Notifications (token-based / .p8 auth) over HTTP/2.

USER-FACING push (announcements, offers, reminders). This is NOT App Store Server
Notifications V2 (appstore.py) — that handles IAP webhooks; this sends alerts to
devices.

Auth: an ES256 JWT signed with the Apple .p8 key (via `cryptography`, already a
backend dependency). Transport: HTTP/2 to Apple (required by APNs) via `httpx`.
A single provider JWT is reused for ~50 minutes (Apple accepts 20–60 min).

Send results are reported per-token so the caller can prune dead tokens:
  - 200            → delivered
  - 410            → token Unregistered (delete it)
  - 400 BadDeviceToken / DeviceTokenNotForTopic → delete it
  - anything else  → transient/log (keep the token)
"""
from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass

import config

try:
    import httpx  # HTTP/2 client (requirements: httpx[http2])
    _HTTPX = True
except Exception:  # noqa: BLE001 — surfaced via apns_sendable()
    _HTTPX = False

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils as asym_utils
from cryptography.hazmat.primitives.serialization import load_pem_private_key


_SANDBOX_HOST = "https://api.sandbox.push.apple.com"
_PROD_HOST = "https://api.push.apple.com"

# Cached provider token (JWT) — refreshed well within Apple's 60-minute limit.
_jwt_cache: dict = {"token": None, "made_at": 0.0}
_JWT_TTL = 50 * 60


def sendable() -> bool:
    """Credentials present AND the HTTP/2 client importable."""
    return config.apns_ready() and _HTTPX


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _provider_jwt() -> str:
    """Build (and cache) the ES256 provider token signed with the .p8 key."""
    now = time.time()
    if _jwt_cache["token"] and (now - _jwt_cache["made_at"]) < _JWT_TTL:
        return _jwt_cache["token"]

    header = {"alg": "ES256", "kid": config.APNS_KEY_ID}
    claims = {"iss": config.APNS_TEAM_ID, "iat": int(now)}
    signing_input = f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(claims).encode())}".encode()

    key = load_pem_private_key(config.apns_private_key_pem().encode(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise ValueError("APNs .p8 is not an EC (ES256) private key")
    der_sig = key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    # JWT needs a raw r||s (64-byte) signature, not DER.
    r, s = asym_utils.decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")

    token = f"{signing_input.decode()}.{_b64url(raw_sig)}"
    _jwt_cache.update(token=token, made_at=now)
    return token


@dataclass
class PushResult:
    token: str
    ok: bool
    status: int
    should_delete: bool   # dead token → caller should remove it
    reason: str = ""


def _host() -> str:
    return _SANDBOX_HOST if config.APNS_USE_SANDBOX else _PROD_HOST


def send(tokens: list[str], title: str, body: str,
         payload_extra: dict | None = None,
         collapse_id: str | None = None) -> list[PushResult]:
    """Send one alert to many device tokens. Returns a per-token result list.
    No-op (empty) if APNs isn't configured — never raises on a missing config."""
    if not sendable() or not tokens:
        return []

    aps = {"alert": {"title": title, "body": body}, "sound": "default"}
    payload = {"aps": aps}
    if payload_extra:
        payload.update(payload_extra)
    body_bytes = json.dumps(payload).encode()

    jwt = _provider_jwt()
    headers = {
        "authorization": f"bearer {jwt}",
        "apns-topic": config.APNS_BUNDLE_ID,
        "apns-push-type": "alert",
        "apns-priority": "10",
    }
    if collapse_id:
        headers["apns-collapse-id"] = collapse_id[:64]

    results: list[PushResult] = []
    with httpx.Client(http2=True, base_url=_host(), timeout=15) as client:
        for tok in tokens:
            tok = (tok or "").strip()
            if not tok:
                continue
            try:
                resp = client.post(f"/3/device/{tok}", headers=headers, content=body_bytes)
            except Exception as e:  # noqa: BLE001 — transient network; keep the token
                results.append(PushResult(tok, False, 0, False, f"network: {e}"))
                continue
            code = resp.status_code
            if code == 200:
                results.append(PushResult(tok, True, 200, False))
                continue
            reason = ""
            try:
                reason = (resp.json() or {}).get("reason", "")
            except Exception:  # noqa: BLE001
                reason = resp.text[:120]
            dead = code == 410 or reason in ("Unregistered", "BadDeviceToken", "DeviceTokenNotForTopic")
            results.append(PushResult(tok, False, code, dead, reason))
    return results
