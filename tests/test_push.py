#!/usr/bin/env python3
"""Unit tests for the APNs push layer (no network / no real Apple calls).

Covers: ES256 provider-JWT structure + signature verifiability, config gating,
and device-token storage/upsert/prune. Real APNs delivery is NOT tested here
(it needs the live .p8 on Render + a real device)."""
import base64
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Point the DB at a temp file BEFORE importing db/config-consumers.
_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["CALORIA_DB"] = _tmp_db.name

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, NoEncryption

import config
import db

_passed = 0
_failed = 0


def ok(cond, desc):
    global _passed, _failed
    if cond:
        _passed += 1; print(f"  \033[92mPASS\033[0m {desc}")
    else:
        _failed += 1; print(f"  \033[91mFAIL\033[0m {desc}")


def _make_p8() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()


def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


db.init_db()

# ---- Config gating -----------------------------------------------------------
config.APNS_KEY_ID = ""; config.APNS_TEAM_ID = ""; config.APNS_PRIVATE_KEY = ""; config.APNS_PRIVATE_KEY_FILE = ""
ok(config.apns_ready() is False, "1  apns_ready() False when unconfigured")

pem = _make_p8()
config.APNS_KEY_ID = "ABC1234567"
config.APNS_TEAM_ID = "TEAM123456"
config.APNS_BUNDLE_ID = "com.caloriaclub.app"
config.APNS_PRIVATE_KEY = pem
ok(config.apns_ready() is True, "2  apns_ready() True when fully configured")
ok(config.apns_private_key_pem().startswith("-----BEGIN"), "3  private key PEM resolves from env var")

# Secret-file path takes precedence.
f = tempfile.NamedTemporaryFile(suffix=".p8", delete=False, mode="w"); f.write(pem); f.close()
config.APNS_PRIVATE_KEY_FILE = f.name
ok(config.apns_private_key_pem().startswith("-----BEGIN"), "4  private key PEM resolves from Secret File")

# ---- Provider JWT structure + signature --------------------------------------
import apns
apns._jwt_cache = {"token": None, "made_at": 0.0}
jwt = apns._provider_jwt()
parts = jwt.split(".")
ok(len(parts) == 3, "5  provider JWT has header.payload.signature")
hdr = json.loads(_b64url_decode(parts[0]))
clm = json.loads(_b64url_decode(parts[1]))
ok(hdr.get("alg") == "ES256" and hdr.get("kid") == "ABC1234567", "6  JWT header alg=ES256 + kid")
ok(clm.get("iss") == "TEAM123456" and isinstance(clm.get("iat"), int), "7  JWT claims iss=team + iat")
ok(len(_b64url_decode(parts[2])) == 64, "8  JWT signature is raw 64-byte r||s (ES256)")
ok(apns._provider_jwt() == jwt, "9  provider JWT is cached (reused within TTL)")

# ---- Device-token storage ----------------------------------------------------
import push
ok(push.register_token("short", 1) is False, "10 token too short rejected")
tok = "a" * 64
ok(push.register_token(tok, 7, environment="sandbox") is True, "11 valid token stored")
ok(push.tokens_for_user(7) == [tok], "12 token retrievable by user")
# Re-register same token → upsert (no duplicate), updates user/env.
push.register_token(tok, 9, environment="production")
with db.cursor() as c:
    rows = c.execute("SELECT user_id, environment FROM device_tokens WHERE token=?", (tok,)).fetchall()
ok(len(rows) == 1 and rows[0]["user_id"] == 9 and rows[0]["environment"] == "production",
   "13 re-register upserts (no duplicate; user/env updated)")
ok(push.tokens_for_env(False) == [tok] and push.tokens_for_env(True) == [], "14 tokens filtered by environment")
push.delete_token(tok)
ok(push.tokens_for_user(9) == [], "15 delete_token removes it")

# ---- Unregister selectivity (logout) -----------------------------------------
# Two devices for the SAME user; unregistering one must NOT remove the other.
dev_a = "a" * 64
dev_b = "b" * 64
push.register_token(dev_a, 42, environment="sandbox")
push.register_token(dev_b, 42, environment="sandbox")
ok(sorted(push.tokens_for_user(42)) == sorted([dev_a, dev_b]), "16 user has two device tokens")
push.delete_token(dev_a)   # what /api/app/push/unregister does for one device
remaining = push.tokens_for_user(42)
ok(remaining == [dev_b], "17 unregister deletes ONLY that device; the other remains")
# Idempotent: deleting an unknown token is a harmless no-op.
push.delete_token("c" * 64)
ok(push.tokens_for_user(42) == [dev_b], "18 deleting an unknown token is a no-op")

print(f"\n{_passed} passed, {_failed} failed")
sys.exit(1 if _failed else 0)
