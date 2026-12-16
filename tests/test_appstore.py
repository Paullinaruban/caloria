#!/usr/bin/env python3
"""Tests for appstore.verify_signed_transaction (StoreKit 2 JWS verification).

Builds a REAL 3-cert EC chain (root → intermediate → leaf) with `cryptography`,
signs a JWS exactly as Apple does (ES256, x5c header), and checks that the verifier:
  • accepts a valid transaction anchored to the pinned root;
  • rejects a tampered payload, a wrong/foreign root, an unknown productId,
    a bundleId mismatch, a revoked transaction; and
  • FAILS CLOSED when no trusted root is configured.

Run:  python3 tests/test_appstore.py   (requires `cryptography`)
"""
import os
import sys
import json
import base64
import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

import tempfile  # noqa: E402
os.environ.setdefault("CALORIA_DB",
                      tempfile.NamedTemporaryFile(prefix="caloria_as_", suffix=".db",
                                                  delete=False).name)
os.environ.setdefault("STRIPE_SECRET_KEY", "sk_test_dummy")

import config  # noqa: E402
import appstore  # noqa: E402
import db  # noqa: E402
import auth  # noqa: E402
db.init_db()

from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric import utils as asym_utils


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _mk_cert(subject, issuer_cert, issuer_key, subject_key, ca=False):
    now = datetime.datetime.utcnow()
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .issuer_name(issuer_cert.subject if issuer_cert else
                     x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .public_key(subject_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    return builder.sign(issuer_key, hashes.SHA256())


def build_chain():
    root_key = ec.generate_private_key(ec.SECP384R1())
    root = _mk_cert("Apple Root CA - G3 (TEST)", None, root_key, root_key, ca=True)
    inter_key = ec.generate_private_key(ec.SECP256R1())
    inter = _mk_cert("Apple Intermediate (TEST)", root, root_key, inter_key, ca=True)
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf = _mk_cert("Apple Leaf (TEST)", inter, inter_key, leaf_key, ca=False)
    return (root, root_key), (inter, inter_key), (leaf, leaf_key)


def make_jws(leaf, leaf_key, inter, root, payload):
    x5c = [base64.b64encode(c.public_bytes(serialization.Encoding.DER)).decode("ascii")
           for c in (leaf, inter, root)]
    header = {"alg": "ES256", "x5c": x5c}
    h = _b64url(json.dumps(header, separators=(",", ":")).encode())
    p = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = (h + "." + p).encode("ascii")
    der = leaf_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = asym_utils.decode_dss_signature(der)
    raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return h + "." + p + "." + _b64url(raw)


def root_der(root):
    return root.public_bytes(serialization.Encoding.DER)


_passed = _failed = 0
_tests = []


def test(desc):
    def deco(fn):
        _tests.append((desc, fn)); return fn
    return deco


(ROOT, ROOT_KEY), (INTER, INTER_KEY), (LEAF, LEAF_KEY) = build_chain()
GOOD_PAYLOAD = {"bundleId": "com.caloriaclub.app",
                "productId": "com.caloriaclub.app.premium.yearly.wheel",
                "expiresDate": 9999999999000}
ALLOWED = set(config.IOS_PRODUCTS.values())


@test("1  valid signed transaction anchored to the pinned root → accepted")
def _():
    jws = make_jws(LEAF, LEAF_KEY, INTER, ROOT, GOOD_PAYLOAD)
    out = appstore.verify_signed_transaction(
        jws, trusted_root_der=root_der(ROOT), allowed_products=ALLOWED)
    assert out["productId"] == GOOD_PAYLOAD["productId"], out


@test("2  tampered payload → rejected (signature invalid)")
def _():
    jws = make_jws(LEAF, LEAF_KEY, INTER, ROOT, GOOD_PAYLOAD)
    h, p, s = jws.split(".")
    bad = json.dumps({**GOOD_PAYLOAD, "productId": "com.caloriaclub.app.premium.monthly"},
                     separators=(",", ":")).encode()
    tampered = h + "." + _b64url(bad) + "." + s
    try:
        appstore.verify_signed_transaction(tampered, trusted_root_der=root_der(ROOT),
                                           allowed_products=ALLOWED)
        assert False, "tampered payload must be rejected"
    except appstore.AppStoreError:
        pass


@test("3  foreign root (not the pin) → rejected")
def _():
    (OTHER_ROOT, _), _, _ = build_chain()
    jws = make_jws(LEAF, LEAF_KEY, INTER, ROOT, GOOD_PAYLOAD)
    try:
        appstore.verify_signed_transaction(jws, trusted_root_der=root_der(OTHER_ROOT),
                                           allowed_products=ALLOWED)
        assert False, "chain not anchored to the pinned root must be rejected"
    except appstore.AppStoreError as e:
        assert "anchor" in str(e).lower(), e


@test("4  no trusted root configured → FAILS CLOSED (no grant)")
def _():
    # Force both config sources empty so _pinned_root_der() returns None.
    saved_pem, saved_file = config.APPLE_ROOT_CA_G3_PEM, config.APPLE_ROOT_CA_G3_FILE
    config.APPLE_ROOT_CA_G3_PEM, config.APPLE_ROOT_CA_G3_FILE = "", "/nonexistent/x.pem"
    try:
        jws = make_jws(LEAF, LEAF_KEY, INTER, ROOT, GOOD_PAYLOAD)
        try:
            appstore.verify_signed_transaction(jws, allowed_products=ALLOWED)
            assert False, "must refuse to grant when no root is configured"
        except appstore.AppStoreError as e:
            assert "not configured" in str(e).lower(), e
    finally:
        config.APPLE_ROOT_CA_G3_PEM, config.APPLE_ROOT_CA_G3_FILE = saved_pem, saved_file


@test("5  unknown productId → rejected")
def _():
    jws = make_jws(LEAF, LEAF_KEY, INTER, ROOT, {**GOOD_PAYLOAD, "productId": "com.evil.pro"})
    try:
        appstore.verify_signed_transaction(jws, trusted_root_der=root_der(ROOT),
                                           allowed_products=ALLOWED)
        assert False, "unknown productId must be rejected"
    except appstore.AppStoreError as e:
        assert "productid" in str(e).lower(), e


@test("6  bundleId mismatch → rejected")
def _():
    jws = make_jws(LEAF, LEAF_KEY, INTER, ROOT, {**GOOD_PAYLOAD, "bundleId": "com.someone.else"})
    try:
        appstore.verify_signed_transaction(jws, trusted_root_der=root_der(ROOT),
                                           allowed_products=ALLOWED)
        assert False, "bundleId mismatch must be rejected"
    except appstore.AppStoreError as e:
        assert "bundleid" in str(e).lower(), e


@test("7  revoked transaction → rejected")
def _():
    jws = make_jws(LEAF, LEAF_KEY, INTER, ROOT, {**GOOD_PAYLOAD, "revocationDate": 1000})
    try:
        appstore.verify_signed_transaction(jws, trusted_root_der=root_der(ROOT),
                                           allowed_products=ALLOWED, now=2.0)
        assert False, "revoked transaction must be rejected"
    except appstore.AppStoreError as e:
        assert "revoked" in str(e).lower(), e


def make_notification(leaf, leaf_key, inter, root, *, ntype, txn_payload, subtype=None):
    """Build an App Store Server Notification V2 signedPayload (outer JWS) whose
    data.signedTransactionInfo is an inner signed-transaction JWS."""
    inner = make_jws(leaf, leaf_key, inter, root, txn_payload)
    note = {"notificationType": ntype, "subtype": subtype,
            "data": {"bundleId": "com.caloriaclub.app", "environment": "Sandbox",
                     "signedTransactionInfo": inner}}
    return make_jws(leaf, leaf_key, inter, root, note)


def _mk_user_with_tx(original_tx):
    import datetime
    with db.cursor() as c:
        cur = c.execute(
            "INSERT INTO users (email, name, pw_salt, pw_hash, plan, created_at, "
            "iap_active, iap_provider, iap_original_tx) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"n{original_tx}@test.dev", "N", "s", "h", "premium",
             datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
             1, "app_store", str(original_tx)),
        )
        return cur.lastrowid


@test("8  verify_notification decodes type + nested verified transaction")
def _():
    note = make_notification(LEAF, LEAF_KEY, INTER, ROOT, ntype="DID_RENEW",
                             txn_payload={**GOOD_PAYLOAD, "originalTransactionId": "OT1"})
    out = appstore.verify_notification(note, trusted_root_der=root_der(ROOT))
    assert out["notificationType"] == "DID_RENEW", out
    assert out["transaction"]["originalTransactionId"] == "OT1", out


@test("9  DID_RENEW → account stays active (expiry in the future)")
def _():
    uid = _mk_user_with_tx("OT_renew")
    note = make_notification(LEAF, LEAF_KEY, INTER, ROOT, ntype="DID_RENEW",
                             txn_payload={**GOOD_PAYLOAD, "originalTransactionId": "OT_renew",
                                          "expiresDate": 9999999999000})
    decoded = appstore.verify_notification(note, trusted_root_der=root_der(ROOT))
    status = appstore.handle_notification(decoded)
    assert status.startswith("active:"), status
    assert bool(auth._get_user(uid)["iap_active"]) is True


@test("10 EXPIRED and REFUND → account goes inactive")
def _():
    for ntype in ("EXPIRED", "REFUND"):
        uid = _mk_user_with_tx(f"OT_{ntype}")
        note = make_notification(LEAF, LEAF_KEY, INTER, ROOT, ntype=ntype,
                                 txn_payload={**GOOD_PAYLOAD, "originalTransactionId": f"OT_{ntype}",
                                              "expiresDate": 1000})
        decoded = appstore.verify_notification(note, trusted_root_der=root_der(ROOT))
        status = appstore.handle_notification(decoded)
        assert status.startswith("inactive:"), status
        assert bool(auth._get_user(uid)["iap_active"]) is False


@test("11 cancellation (auto-renew off) keeps access until expiry → still active")
def _():
    uid = _mk_user_with_tx("OT_cancel")
    note = make_notification(LEAF, LEAF_KEY, INTER, ROOT,
                             ntype="DID_CHANGE_RENEWAL_STATUS", subtype="AUTO_RENEW_DISABLED",
                             txn_payload={**GOOD_PAYLOAD, "originalTransactionId": "OT_cancel",
                                          "expiresDate": 9999999999000})
    decoded = appstore.verify_notification(note, trusted_root_der=root_der(ROOT))
    status = appstore.handle_notification(decoded)
    assert status.startswith("active:"), status  # access continues to period end


@test("12 notification for an unknown account → no-op (unmatched)")
def _():
    note = make_notification(LEAF, LEAF_KEY, INTER, ROOT, ntype="DID_RENEW",
                             txn_payload={**GOOD_PAYLOAD, "originalTransactionId": "OT_nobody"})
    decoded = appstore.verify_notification(note, trusted_root_der=root_der(ROOT))
    assert appstore.handle_notification(decoded).startswith("unmatched:")


@test("13 configured Apple root is ENFORCED (test chain not anchored to Apple → rejected)")
def _():
    # No trusted_root_der override → uses the real pinned Apple Root CA G3 from config.
    # Our test chain is NOT Apple's root, so a genuine attacker chain must be rejected.
    assert appstore._pinned_root_der() is not None, "Apple root must be configured for this test"
    jws = make_jws(LEAF, LEAF_KEY, INTER, ROOT, GOOD_PAYLOAD)
    try:
        appstore.verify_signed_transaction(jws, allowed_products=ALLOWED)
        assert False, "a non-Apple chain must be rejected against the pinned root"
    except appstore.AppStoreError as e:
        assert "anchor" in str(e).lower(), e


if __name__ == "__main__":
    for desc, fn in _tests:
        try:
            fn(); _passed += 1; print(f"  \033[92mPASS\033[0m {desc}")
        except Exception as e:  # noqa: BLE001
            _failed += 1
            import traceback
            print(f"  \033[91mFAIL\033[0m {desc}\n        {e}")
            traceback.print_exc()
    print(f"\n{_passed} passed, {_failed} failed")
    sys.exit(1 if _failed else 0)
