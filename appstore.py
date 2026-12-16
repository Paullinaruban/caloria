"""appstore.py — StoreKit 2 signed-transaction (JWS) verification.

The native iOS app sends Apple's signed transaction (`Transaction.jwsRepresentation`)
to /api/app/iap/grant. Before granting Premium, the backend verifies it HERE:

  1. Parse the JWS header's x5c certificate chain (leaf → intermediate → root).
  2. Verify the chain: each certificate is signed by the next; the root is self-signed.
  3. PIN the root to Apple Root CA G3 (config.APPLE_ROOT_CA_G3_PEM / _FILE).
  4. ES256-verify the JWS signature with the leaf certificate's public key.
  5. Validate the payload claims (bundleId, productId, not revoked).

Fails CLOSED: a missing crypto library, an unconfigured/mismatched root, or any
failed check raises AppStoreError and NO entitlement is granted. This makes the
grant endpoint safe to expose — a caller cannot forge a transaction without Apple's
private key, and cannot bypass verification by omitting configuration.
"""
import base64
import json
import os
import time

import config


class AppStoreError(Exception):
    """Raised when a signed transaction cannot be verified (never grant on this)."""


def _b64url(seg: str) -> bytes:
    return base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4))


def _crypto():
    """Import the crypto primitives lazily so the rest of the backend keeps working
    even if `cryptography` is absent — but verification then fails closed."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric import utils as asym_utils
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.exceptions import InvalidSignature
        return x509, ec, asym_utils, hashes, serialization, InvalidSignature
    except Exception as e:  # noqa: BLE001
        raise AppStoreError(f"crypto library unavailable: {e}")


def _pinned_root_der():
    """DER bytes of the trusted Apple Root CA G3, from config (PEM env or file), or
    None when not configured."""
    pem = (getattr(config, "APPLE_ROOT_CA_G3_PEM", "") or "").strip()
    path = (getattr(config, "APPLE_ROOT_CA_G3_FILE", "") or "").strip()
    if not pem and path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            pem = f.read()
    if not pem:
        return None
    x509, _ec, _u, _h, serialization, _i = _crypto()
    cert = x509.load_pem_x509_certificate(pem.encode("utf-8"))
    return cert.public_bytes(serialization.Encoding.DER)


def _verify_cert_signed_by(child, issuer):
    """Raise unless `child`'s signature verifies under `issuer`'s public key."""
    _x509, ec, _u, _h, _s, _InvalidSignature = _crypto()
    try:
        issuer.public_key().verify(
            child.signature,
            child.tbs_certificate_bytes,
            ec.ECDSA(child.signature_hash_algorithm),
        )
    except Exception:  # noqa: BLE001
        raise AppStoreError("certificate chain signature invalid")


def verify_jws(jws, *, trusted_root_der=None) -> dict:
    """Verify an Apple JWS (ES256 + x5c chain anchored to the pinned Apple Root CA G3)
    and return its decoded payload. Shared by signed transactions AND App Store Server
    Notifications. Raises AppStoreError on any failure (never trust on raise)."""
    if not isinstance(jws, str) or jws.count(".") != 2:
        raise AppStoreError("malformed JWS")
    x509, ec, asym_utils, hashes, serialization, InvalidSignature = _crypto()

    header_b64, payload_b64, sig_b64 = jws.split(".")
    try:
        header = json.loads(_b64url(header_b64))
    except Exception:  # noqa: BLE001
        raise AppStoreError("bad JWS header")
    if (header.get("alg") or "").upper() != "ES256":
        raise AppStoreError("unexpected JWS algorithm")
    x5c = header.get("x5c")
    if not (isinstance(x5c, list) and len(x5c) >= 2):
        raise AppStoreError("missing x5c certificate chain")

    certs = []
    for c in x5c:
        try:
            certs.append(x509.load_der_x509_certificate(base64.b64decode(c)))
        except Exception:  # noqa: BLE001
            raise AppStoreError("bad certificate in chain")
    leaf, root = certs[0], certs[-1]

    # chain links + self-signed root
    for i in range(len(certs) - 1):
        _verify_cert_signed_by(certs[i], certs[i + 1])
    _verify_cert_signed_by(root, root)

    # pin the root to Apple Root CA G3
    pin = trusted_root_der if trusted_root_der is not None else _pinned_root_der()
    if pin is None:
        raise AppStoreError(
            "Apple root CA not configured (set APPLE_ROOT_CA_G3_PEM) — refusing to trust")
    if root.public_bytes(serialization.Encoding.DER) != pin:
        raise AppStoreError("certificate chain does not anchor to the pinned Apple root")

    # ES256-verify the JWS body with the leaf public key
    signing_input = (header_b64 + "." + payload_b64).encode("ascii")
    raw = _b64url(sig_b64)
    if len(raw) != 64:
        raise AppStoreError("bad signature length")
    r = int.from_bytes(raw[:32], "big")
    s = int.from_bytes(raw[32:], "big")
    try:
        leaf.public_key().verify(
            asym_utils.encode_dss_signature(r, s), signing_input,
            ec.ECDSA(hashes.SHA256()),
        )
    except InvalidSignature:
        raise AppStoreError("JWS signature is invalid")

    return json.loads(_b64url(payload_b64))


def verify_signed_transaction(jws, *, trusted_root_der=None, expected_bundle_id=None,
                              allowed_products=None, now=None) -> dict:
    """Verify a StoreKit 2 signed transaction (JWS) AND validate its claims
    (bundleId, productId, revocation). Returns the decoded payload; raises on failure."""
    payload = verify_jws(jws, trusted_root_der=trusted_root_der)
    bid = expected_bundle_id or getattr(config, "APP_BUNDLE_ID", "com.caloriaclub.app")
    if bid and payload.get("bundleId") != bid:
        raise AppStoreError("bundleId mismatch")
    if allowed_products is not None and payload.get("productId") not in allowed_products:
        raise AppStoreError("unknown productId")
    now_ms = int((now if now is not None else time.time()) * 1000)
    rev = payload.get("revocationDate")
    if rev and int(rev) <= now_ms:
        raise AppStoreError("transaction has been revoked")
    return payload


def verify_notification(signed_payload, *, trusted_root_der=None) -> dict:
    """Verify an App Store Server Notification V2 `signedPayload` (JWS) and return a
    dict with the decoded notification plus its verified transaction info:
      {notificationType, subtype, bundleId, environment, transaction}
    where `transaction` is the verified `signedTransactionInfo` payload (or None).
    Raises AppStoreError if the outer or inner JWS cannot be verified."""
    note = verify_jws(signed_payload, trusted_root_der=trusted_root_der)
    data = note.get("data") or {}
    txn = None
    signed_txn = data.get("signedTransactionInfo")
    if signed_txn:
        # Inner transaction JWS: verify signature/chain/pin (claims checked by caller).
        txn = verify_jws(signed_txn, trusted_root_der=trusted_root_der)
    return {
        "notificationType": note.get("notificationType"),
        "subtype": note.get("subtype"),
        "bundleId": data.get("bundleId") or (txn or {}).get("bundleId"),
        "environment": data.get("environment"),
        "transaction": txn,
    }


# --------------------------------------------------------------------------- #
# App Store Server Notifications V2 — apply a verified notification to an account
# --------------------------------------------------------------------------- #
# Notification types that END entitlement (the rest keep/extend it; the actual
# active/inactive decision also honors the transaction's expiry + revocation).
_ENDING = {"EXPIRED", "GRACE_PERIOD_EXPIRED", "REFUND", "REVOKE"}


def _user_id_by_original_tx(original_tx):
    if not original_tx:
        return None
    import db
    with db.cursor() as c:
        r = c.execute(
            "SELECT id FROM users WHERE iap_original_tx = ? LIMIT 1", (str(original_tx),)
        ).fetchone()
    return r["id"] if r else None


def handle_notification(decoded, *, now=None) -> str:
    """Apply a VERIFIED App Store Server Notification to the matching Caloria account.
    `decoded` is verify_notification()'s result. Returns a short status string.
    Maps renewals/cancellations/refunds/expiry/billing-issues to the single backend
    entitlement (iap_active), reusing revenuecat.set_entitlement so the Stripe-link
    guard and plan logic are shared. No-op (logged) if the account can't be matched."""
    import revenuecat
    txn = decoded.get("transaction") or {}
    ntype = (decoded.get("notificationType") or "").upper()
    original_tx = txn.get("originalTransactionId")
    uid = _user_id_by_original_tx(original_tx)
    if not uid:
        return f"unmatched:{ntype}:{original_tx}"

    now_ms = int((now if now is not None else time.time()) * 1000)
    revoked = bool(txn.get("revocationDate") and int(txn["revocationDate"]) <= now_ms)
    expires = txn.get("expiresDate")
    expired = bool(expires and int(expires) <= now_ms)
    # Active unless the type ends it, it's revoked, or the period has lapsed. A
    # cancellation (auto-renew off) keeps access until expiresDate, so it stays active.
    active = not (ntype in _ENDING or revoked or expired)

    expires_iso = None
    if expires:
        try:
            import datetime
            expires_iso = datetime.datetime.utcfromtimestamp(int(expires) / 1000.0)\
                .strftime("%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError, OverflowError):
            expires_iso = None

    revenuecat.set_entitlement(
        uid, active=active, provider="app_store",
        product=txn.get("productId"), expires_iso=expires_iso,
    )
    return f"{'active' if active else 'inactive'}:{ntype}:user{uid}"
