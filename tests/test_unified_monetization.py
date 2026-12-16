#!/usr/bin/env python3
"""Unified-monetization backend tests (Phase 1).

Self-contained: a throwaway SQLite DB + a FAKE Stripe transport, so every
assertion exercises the REAL config/wheel/billing code without any network or
real Stripe. Validates the unified model:

  • Two plans only: Monthly $19.99, Yearly $99 (quarterly retired).
  • 3-day free trial on the STANDARD plans; promo checkouts bypass the trial.
  • Lucky Wheel = TWO outcomes, backend-weighted 70% monthly / 30% yearly.
  • Wheel first-period prices exact: $12 first month (then $19.99),
    $49.99 first year (then $99), via Stripe `duration: once` amount_off coupons.
  • Permanent prize (TTL 0 → never expires), one spin per account, and the
    account-bound gating (subscribed / redeemed / already-won / paywall gate).
  • iOS prize → Apple product mapping + RevenueCat redemption hook.

Run:  python3 tests/test_unified_monetization.py
"""
import os
import sys
import tempfile
import datetime

# Env MUST be set before importing config (constants read env once). Prices are
# LEFT UNSET so they auto-mint from config and we can assert exact unit_amount.
_TMPDB = tempfile.NamedTemporaryFile(prefix="caloria_unified_", suffix=".db", delete=False).name
os.environ.update({
    "CALORIA_DB": _TMPDB,
    "STRIPE_SECRET_KEY": "sk_test_dummy_key",
    "STRIPE_WEBHOOK_SECRET": "whsec_dummy",
    "TRIAL_DAYS": "3",
    "TRIAL_LAUNCH_AT": "2026-11-03",
    "TRIAL_FINGERPRINT_ENFORCE": "false",
    "REQUIRE_EMAIL_VERIFICATION": "false",
    "BASE_CURRENCY": "USD",
    "WHEEL_ENABLED": "true",
    # defaults: WHEEL_WEIGHT_MONTHLY=70, WHEEL_WEIGHT_YEARLY=30, TTL=0
})

_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND = os.path.dirname(_HERE)
sys.path.insert(0, _BACKEND)

import config    # noqa: E402
import db          # noqa: E402
import auth        # noqa: E402
import billing     # noqa: E402
import wheel       # noqa: E402

db.init_db()


class FakeStripe:
    def __init__(self):
        self.calls = []
        self._seq = 0

    def __call__(self, path, params=None, method="POST", idempotency_key=None):
        self.calls.append((method, path, dict(params or {}), idempotency_key))
        self._seq += 1
        if path == "checkout/sessions":
            return {"id": f"cs_{self._seq}", "url": f"https://checkout.stripe.test/cs_{self._seq}"}
        if path == "products":
            return {"id": f"prod_{self._seq}"}
        if path == "prices":
            return {"id": f"price_{self._seq}"}
        if path == "coupons":
            return {"id": f"coupon_{self._seq}"}
        if path.startswith("subscriptions/"):
            return {"id": path.split("/", 1)[1], "status": "active"}
        return {}


FAKE = FakeStripe()
billing._stripe = FAKE

_uid = 0


def make_user(**cols):
    global _uid
    _uid += 1
    base = {"email": cols.pop("email", f"u{_uid}@test.dev"), "name": f"User {_uid}",
            "pw_salt": "s", "pw_hash": "h", "plan": "free",
            "created_at": datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")}
    base.update(cols)
    keys = ", ".join(base.keys()); qs = ", ".join("?" for _ in base)
    with db.cursor() as c:
        return c.execute(f"INSERT INTO users ({keys}) VALUES ({qs})", tuple(base.values())).lastrowid


def row(uid):
    return auth._get_user(uid)


def session_params(label=None):
    """Return the params of the most recent checkout/sessions POST."""
    for method, path, params, _ in reversed(FAKE.calls):
        if path == "checkout/sessions":
            return params
    raise AssertionError("no checkout/sessions call recorded")


def find_price_post(unit_amount, interval_key):
    for _, path, params, _ in FAKE.calls:
        if path == "prices" and params.get("unit_amount") == unit_amount:
            return params
    return None


def find_coupon_post(**must):
    for _, path, params, _ in FAKE.calls:
        if path == "coupons" and all(params.get(k) == v for k, v in must.items()):
            return params
    return None


# ----------------------------------------------------------------------------
_passed = _failed = 0
_tests = []


def test(desc):
    def deco(fn):
        _tests.append((desc, fn)); return fn
    return deco


def force_prize(p):
    wheel.pick_prize = lambda: p  # type: ignore


# === 1. Weighted probability: 70/30, two outcomes, non-uniform ==============
@test("1  pick_prize ~70/30 over 100k draws, two outcomes only, NOT uniform")
def _():
    import collections
    real = wheel.pick_prize  # keep the real CSPRNG version for this stat test
    import importlib; importlib.reload(wheel) if False else None
    # Use the genuine implementation (not a forced stub):
    from wheel import pick_prize as _pp  # noqa
    c = collections.Counter(_pp() for _ in range(100_000))
    assert set(c) <= {"monthly", "yearly"}, f"only two outcomes expected, got {set(c)}"
    m, y = c["monthly"] / 100_000, c["yearly"] / 100_000
    assert 0.675 <= m <= 0.725, f"monthly {m:.3f} not ≈0.70"
    assert 0.275 <= y <= 0.325, f"yearly {y:.3f} not ≈0.30"
    assert m > y, "monthly must be the more likely outcome"
    assert c["quarterly"] == 0, "quarterly is retired"


# === 2. Exact promo math + coupon spec + iOS product ========================
@test("2  wheel_prize_config: monthly 1999→1299 ($7.00 off), yearly 9900→4999 ($49.01 off)")
def _():
    m = config.wheel_prize_config("monthly")
    assert m["regular_cents"] == 1999 and m["promo_cents"] == 1299, m
    assert m["coupon"] == {"amount_off": 700, "currency": "usd"}, m
    assert m["ios_product"] == "com.caloriaclub.app.premium.monthly.wheel", m
    y = config.wheel_prize_config("yearly")
    assert y["regular_cents"] == 9900 and y["promo_cents"] == 4999, y
    assert y["coupon"] == {"amount_off": 4901, "currency": "usd"}, y
    assert y["ios_product"] == "com.caloriaclub.app.premium.yearly.wheel", y
    try:
        config.wheel_prize_config("quarterly"); assert False, "quarterly must raise"
    except ValueError:
        pass


# === 3. Display copy ========================================================
@test("3  prize_offer: $12.99→$19.99/month, $49.99→$99/year, no trial")
def _():
    mo = wheel.prize_offer("monthly")
    assert mo["promo_price"] == "$12.99" and "$19.99/month" in mo["renewal_terms"], mo
    assert mo["has_trial"] is False
    yr = wheel.prize_offer("yearly")
    assert yr["promo_price"] == "$49.99" and "$99/year" in yr["renewal_terms"], yr


# === 4. Permanent prize (TTL 0 → never expires) =============================
@test("4  TTL 0 → redemption has no expiry and never expires")
def _():
    assert config.WHEEL_OFFER_TTL_HOURS == 0
    off = wheel.create_redemption("sessionpermanent0001")
    r = wheel.get_redemption(off["redemption_id"])
    assert not r.get("expires_at"), f"expected no expiry, got {r.get('expires_at')}"
    assert wheel._is_expired(r) is False


# === 5. Account-bound gating ================================================
@test("5  account_wheel_state: paywall gate → spin → won → redeemed → subscribed")
def _():
    uid = make_user()
    u = row(uid)
    # New account, paywall not dismissed yet → cannot spin.
    st = wheel.account_wheel_state(u)
    assert st["can_spin"] is False and st["reason"] == "paywall_not_dismissed", st
    # Dismiss paywall → eligible to spin.
    with db.cursor() as c:
        c.execute("UPDATE users SET paywall_dismissed_at=? WHERE id=?",
                  (wheel._now_iso(), uid))
    st = wheel.account_wheel_state(row(uid))
    assert st["can_spin"] is True and st["reason"] == "ok", st
    # Spin (bound to the account) → now has a pending prize → cannot spin again.
    force_prize("monthly")
    off = wheel.create_redemption(wheel.new_session(), user_id=uid, email=u["email"])
    st = wheel.account_wheel_state(row(uid))
    assert st["can_spin"] is False and st["reason"] == "already_won", st
    assert st["offer"]["redemption_id"] == off["redemption_id"]
    # Redeem it → blocked as redeemed.
    wheel.mark_redeemed(off["redemption_id"], user_id=uid)
    st = wheel.account_wheel_state(row(uid))
    assert st["can_spin"] is False and st["reason"] == "redeemed", st


@test("6  account_wheel_state: active subscriber is blocked (never shown the wheel)")
def _():
    uid = make_user(plan="premium", subscribed_at="2026-12-01T00:00:00Z")
    st = wheel.account_wheel_state(row(uid))
    assert st["can_spin"] is False and st["reason"] == "subscribed", st


# === 7. One spin per account survives a new session =========================
@test("7  one prize per account: a second spin (new session) returns the SAME prize")
def _():
    uid = make_user()
    with db.cursor() as c:
        c.execute("UPDATE users SET paywall_dismissed_at=? WHERE id=?", (wheel._now_iso(), uid))
    u = row(uid)
    force_prize("yearly")
    o1 = wheel.create_redemption(wheel.new_session(), user_id=uid, email=u["email"])
    o2 = wheel.create_redemption(wheel.new_session(), user_id=uid, email=u["email"])
    assert o2["redemption_id"] == o1["redemption_id"], "same account must keep the same prize"


# === 8. iOS RevenueCat redemption hook ======================================
@test("8  mark_redeemed_by_product: wheel product redeems; standard product is a no-op")
def _():
    uid = make_user()
    u = row(uid)
    force_prize("monthly")
    off = wheel.create_redemption(wheel.new_session(), user_id=uid, email=u["email"])
    # A STANDARD product must NOT redeem the wheel prize.
    assert wheel.mark_redeemed_by_product(u, "com.caloriaclub.app.premium.monthly") is False
    assert wheel.get_redemption(off["redemption_id"])["status"] == "pending"
    # The matching WHEEL product redeems it.
    assert wheel.mark_redeemed_by_product(u, "com.caloriaclub.app.premium.monthly.wheel") is True
    assert wheel.get_redemption(off["redemption_id"])["status"] == "redeemed"


# === 9. Billing: regular MONTHLY keeps the 3-day trial ======================
@test("9  regular monthly checkout → trial_period_days=3, $19.99 recurring, no coupon")
def _():
    uid = make_user()
    billing.create_checkout(row(uid), "monthly")
    p = session_params()
    assert p.get("subscription_data[trial_period_days]") == config.TRIAL_DAYS == 3, p
    assert "discounts[0][coupon]" not in p, "regular checkout must have no coupon"
    assert find_price_post(1999, "month"), "monthly must auto-mint at $19.99"


# === 10. Billing: PROMO yearly → $49.99 first, $99 renew, no trial ==========
@test("10 promo yearly checkout → coupon amount_off 4901 once, no trial, $99 recurring, first=$49.99")
def _():
    uid = make_user()
    with db.cursor() as c:
        c.execute("UPDATE users SET paywall_dismissed_at=? WHERE id=?", (wheel._now_iso(), uid))
    u = row(uid)
    force_prize("yearly")
    off = wheel.create_redemption(wheel.new_session(), user_id=uid, email=u["email"])
    promo = wheel.validate_redemption(off["redemption_id"], row(uid))
    assert promo["interval"] == "yearly" and promo["promo_cents"] == 4999, promo
    billing.create_checkout(row(uid), "yearly", promo=promo)
    p = session_params()
    assert "discounts[0][coupon]" in p, "promo must attach a coupon"
    assert "allow_promotion_codes" not in p, "coupon + allow_promotion_codes is rejected by Stripe"
    assert "subscription_data[trial_period_days]" not in p, "promo checkout must NOT include a trial"
    assert find_price_post(9900, "year"), "yearly must auto-mint at $99"
    assert find_coupon_post(duration="once", amount_off=4901, currency="usd"), \
        "expected a duration=once $49.01 amount_off coupon"


# === 11. Billing: PROMO monthly → $12 first, $19.99 renew ===================
@test("11 promo monthly checkout → coupon amount_off 700 once, no trial, first=$12.99")
def _():
    uid = make_user()
    with db.cursor() as c:
        c.execute("UPDATE users SET paywall_dismissed_at=? WHERE id=?", (wheel._now_iso(), uid))
    u = row(uid)
    force_prize("monthly")
    off = wheel.create_redemption(wheel.new_session(), user_id=uid, email=u["email"])
    promo = wheel.validate_redemption(off["redemption_id"], row(uid))
    assert promo["promo_cents"] == 1299, promo   # $12.99 first month
    billing.create_checkout(row(uid), "monthly", promo=promo)
    p = session_params()
    assert "discounts[0][coupon]" in p and "subscription_data[trial_period_days]" not in p, p
    assert find_coupon_post(duration="once", amount_off=700, currency="usd"), \
        "expected a duration=once $7.00 amount_off coupon"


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
    try:
        os.unlink(_TMPDB)
    except OSError:
        pass
    sys.exit(1 if _failed else 0)
