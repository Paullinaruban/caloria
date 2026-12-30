"""Configuration & lightweight .env loader for the Caloria backend.

Reads secrets from environment variables, falling back to a `backend/.env`
file if present.  Never hard-code keys — see .env.example.
"""
import os
import secrets
from pathlib import Path

_ENV_PATH = Path(__file__).resolve().parent / ".env"


def _load_dotenv(path: Path) -> None:
    """Minimal .env parser (KEY=VALUE lines). Real env vars win."""
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


_load_dotenv(_ENV_PATH)

# --- Vision & generation: OpenAI ---
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
# `OPENAI_MODEL` stays the default for any general use.
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o").strip()
# Vision (meal photo recognition) uses gpt-4o-mini: with detail:"low" + our
# structured prompt + USDA nutrition lookup it recognises food just as well as
# gpt-4o for ~88% less cost (~$0.0008 vs ~$0.0066 per scan, measured). Override
# with OPENAI_VISION_MODEL=gpt-4o only if you ever need maximum recognition.
OPENAI_VISION_MODEL = os.environ.get("OPENAI_VISION_MODEL", "gpt-4o-mini").strip()
# All text-only generation (AI coach, meal-quality coaching text) uses the cheap,
# fast model — ~15x cheaper than gpt-4o with no meaningful quality loss for chat.
OPENAI_TEXT_MODEL = os.environ.get("OPENAI_TEXT_MODEL", "gpt-4o-mini").strip()
OPENAI_IMAGE_MODEL = os.environ.get("OPENAI_IMAGE_MODEL", "dall-e-3").strip()
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").strip()
ENABLE_MEAL_IMAGES = os.environ.get("ENABLE_MEAL_IMAGES", "false").lower() == "true"
# Community content moderation: when the OpenAI Moderation API is unreachable,
# fail-closed (reject/hold the post or comment) instead of fail-open (publish and
# log). Set MODERATION_FAIL_CLOSED=true in production so an outage can never
# silently let unmoderated content through. Default false keeps publishing working
# when moderation is operational and avoids a hard outage blocking the community.
MODERATION_FAIL_CLOSED = os.environ.get("MODERATION_FAIL_CLOSED", "false").lower() == "true"

# --- Nutrition: USDA FoodData Central ---
USDA_API_KEY = os.environ.get("USDA_FDC_API_KEY", "DEMO_KEY").strip()
USDA_BASE_URL = "https://api.nal.usda.gov/fdc/v1"
USDA_DATA_TYPES = ["Foundation", "SR Legacy"]  # reliable per-100g profiles

# --- Stripe subscriptions ---
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "").strip()
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()
# Explicit Stripe Price ids (price_...). When set, checkout uses EXACTLY that Price
# and OVERRIDES auto-creation. Leave blank to auto-create the Price from the amounts
# below (recommended). See explicit_price_id() and billing.create_checkout().
# PRICING (2026-11): monthly $19.99, quarterly $50/3mo, yearly $125/yr.
STRIPE_PRICE_MONTHLY   = os.environ.get("STRIPE_PRICE_MONTHLY", "").strip()    # the $19.99/month Price id (or blank → auto-mint)
STRIPE_PRICE_YEARLY    = os.environ.get("STRIPE_PRICE_YEARLY", "").strip()     # set to your $125/yr LIVE Price id to use it (or blank → auto-mint at $125; never leave the old $99 here)
STRIPE_PRICE_QUARTERLY = os.environ.get("STRIPE_PRICE_QUARTERLY", "").strip()  # the $50/3-month Price id (or blank → auto-mint at $50/3mo)

# ============================================================================
# SUBSCRIPTION PRICING — SINGLE SOURCE OF TRUTH
# ----------------------------------------------------------------------------
# Monthly is a flat $19/month, always presented as a discount: $25 struck through
# with $19 emphasized. Every surface — display strings, the Stripe amount in every
# currency, /api/config, the landing hero/paywalls, and admin MRR — reads the
# helpers below, so one change updates everything at once. All env-overridable.
# The actual Stripe charge uses STRIPE_PRICE_MONTHLY (your $19.99 Price id); if
# unset, a Price is auto-created from MONTHLY_PRICE_USD. Standard plans: monthly
# $19.99, quarterly $50/3mo, yearly $125/yr (all auto-minted when no Price id set).
# ============================================================================
import datetime as _dt

# Display/anchor price only — the real charge is the STRIPE_PRICE_MONTHLY Price id
# set in the environment. Kept in sync with that Price so the UI shows what the
# customer is actually billed ($19.99).
MONTHLY_PRICE_USD_BASE = float(os.environ.get("MONTHLY_PRICE_USD", "19.99"))  # display; charge = STRIPE_PRICE_MONTHLY
MONTHLY_COMPARE_USD    = float(os.environ.get("MONTHLY_COMPARE_USD", "25"))   # struck-through "was" price
YEARLY_PRICE_USD       = float(os.environ.get("YEARLY_PRICE_USD", "99"))
# RETIRED: the 3-month ("quarterly") plan is discontinued (unified monetization,
# 2026-12: only Monthly $19.99 + Yearly $99 are offered). The value is kept so any
# legacy import still resolves, but quarterly is no longer a wheel prize or a
# purchasable plan on either platform.
QUARTERLY_PRICE_USD    = float(os.environ.get("QUARTERLY_PRICE_USD", "50"))


def promo_active(now=None) -> bool:
    """The discount ($25 → $19) is always presented to users."""
    return True


def monthly_price_usd(now=None) -> float:
    """Current monthly price in USD (flat $19)."""
    return MONTHLY_PRICE_USD_BASE


def _fmt_price(symbol, amt) -> str:
    """'$19' for whole amounts, '$19.50' when cents are present."""
    return f"{symbol}{int(amt)}" if float(amt).is_integer() else f"{symbol}{amt:.2f}"


# Per-USD multiplier to derive each market's MONTHLY amount from the USD price.
_MONTHLY_FX_PER_USD = {"USD": 1.0, "EUR": 1.0, "GBP": 1.0, "THB": 35.0}
_YEARLY_MINOR = {"USD": 9900, "THB": 346500, "EUR": 9900, "GBP": 7900}
# 3-month plan minor units ($50 base). USD is authoritative; others approximate for
# Adaptive Pricing fallback (the promo is a USD offer → run with BASE_CURRENCY=USD).
_QUARTERLY_MINOR = {"USD": 5000, "THB": 175000, "EUR": 5000, "GBP": 4200}


def _monthly_minor_units(currency: str, now=None) -> int:
    """Current monthly amount in the currency's smallest unit."""
    amt = monthly_price_usd(now) * _MONTHLY_FX_PER_USD.get(currency, 1.0)
    minor = amt * 100
    if currency == "THB":                 # keep THB to whole baht
        minor = round(minor / 100) * 100
    return int(round(minor))


def price_monthly_display(now=None) -> str:
    return _fmt_price("$", monthly_price_usd(now))               # "$19"


def price_monthly_compare_display(now=None):
    """Struck-through 'was' price shown next to the monthly price ($25)."""
    return _fmt_price("$", MONTHLY_COMPARE_USD)                  # "$25"


PRICE_YEARLY_DISPLAY = _fmt_price("$", YEARLY_PRICE_USD)   # "$125" (static)


# Safety backstop for the yearly price change ($99 → $125). An explicit yearly
# Price id is an accepted, deterministic setup (use your $125 LIVE Price id). The
# ONLY danger is pointing it at the OLD $99 Price. The code cannot read a Price's
# amount without an API call, so warn at startup to confirm the id is the $125 one.
# Leaving it blank also works — yearly then auto-mints at $125. Either way, never
# the old $99. (Purely informational — no behavior change here.)
if STRIPE_PRICE_YEARLY or os.environ.get("STRIPE_PRICE_YEARLY_USD", "").strip():
    print("[caloria][WARN] An explicit yearly Stripe Price id is set "
          "(STRIPE_PRICE_YEARLY/STRIPE_PRICE_YEARLY_USD). Checkout will charge THAT "
          f"exact Price and ignore YEARLY_PRICE_USD=${YEARLY_PRICE_USD:g}. CONFIRM it "
          "is your $125 Price, NOT the old $99 — or leave it blank to auto-mint $125.")


# Back-compat: keep the old module attribute names working, resolved LIVE so the
# promo reversion needs no redeploy (PEP 562 module __getattr__).
def __getattr__(name):
    if name == "MONTHLY_PRICE_USD":
        return monthly_price_usd()
    if name == "PRICE_MONTHLY_DISPLAY":
        return price_monthly_display()
    if name == "PRICE_MONTHLY_COMPARE_DISPLAY":
        return price_monthly_compare_display()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# --- RevenueCat (Apple In-App Purchase now; Google Play later) ---
# The Apple *public* SDK key (starts with "appl_") is safe to expose to the app
# and is served to it via /api/config. The *secret* v1 REST key and the webhook
# Authorization value are server-only — never send them to the client.
REVENUECAT_APPLE_KEY   = os.environ.get("REVENUECAT_APPLE_KEY", "").strip()    # appl_... (public SDK key, iOS)
REVENUECAT_GOOGLE_KEY  = os.environ.get("REVENUECAT_GOOGLE_KEY", "").strip()   # goog_... (public SDK key, Android — later)
REVENUECAT_SECRET_KEY  = os.environ.get("REVENUECAT_SECRET_KEY", "").strip()   # sk_... server REST key (verify + read)
REVENUECAT_WEBHOOK_AUTH = os.environ.get("REVENUECAT_WEBHOOK_AUTH", "").strip()# shared secret you set as the webhook Authorization header
REVENUECAT_ENTITLEMENT = os.environ.get("REVENUECAT_ENTITLEMENT", "premium").strip()  # entitlement id in RevenueCat

# --- Multi-currency pricing (USD, THB, EUR, GBP) ---
# Localized Stripe Price ids per currency + interval. Create these prices in your
# Stripe dashboard and paste their ids here. A currency with a missing price id
# is simply not offered — checkout always falls back to USD.
SUPPORTED_CURRENCIES = ("USD", "THB", "EUR", "GBP")

STRIPE_PRICE_IDS = {
    ("monthly", "USD"): os.environ.get("STRIPE_PRICE_MONTHLY_USD", "").strip(),
    ("yearly",  "USD"): os.environ.get("STRIPE_PRICE_YEARLY_USD", "").strip(),
    ("monthly", "THB"): os.environ.get("STRIPE_PRICE_MONTHLY_THB", "").strip(),
    ("yearly",  "THB"): os.environ.get("STRIPE_PRICE_YEARLY_THB", "").strip(),
    ("monthly", "EUR"): os.environ.get("STRIPE_PRICE_MONTHLY_EUR", "").strip(),
    ("yearly",  "EUR"): os.environ.get("STRIPE_PRICE_YEARLY_EUR", "").strip(),
    ("monthly", "GBP"): os.environ.get("STRIPE_PRICE_MONTHLY_GBP", "").strip(),
    ("yearly",  "GBP"): os.environ.get("STRIPE_PRICE_YEARLY_GBP", "").strip(),
}

# Rough country -> default-currency map (used when the client sends a country
# instead of an explicit currency preference).
_COUNTRY_CURRENCY = {
    "TH": "THB", "GB": "GBP",
    "AT": "EUR", "BE": "EUR", "CY": "EUR", "EE": "EUR", "FI": "EUR", "FR": "EUR",
    "DE": "EUR", "GR": "EUR", "IE": "EUR", "IT": "EUR", "LV": "EUR", "LT": "EUR",
    "LU": "EUR", "MT": "EUR", "NL": "EUR", "PT": "EUR", "SK": "EUR", "SI": "EUR", "ES": "EUR",
}


def normalize_currency(currency: str) -> str:
    c = (currency or "").upper()
    return c if c in SUPPORTED_CURRENCIES else "USD"


def stripe_price_id(interval: str, currency: str) -> str:
    return STRIPE_PRICE_IDS.get((interval, normalize_currency(currency)), "")


def explicit_price_id(interval: str, now=None) -> str:
    """Explicit Stripe Price id to use for checkout (overrides auto-creation).
    Set STRIPE_PRICE_MONTHLY to your $19.99/month Price id, STRIPE_PRICE_YEARLY to
    the $125/year id, and STRIPE_PRICE_QUARTERLY to the $50/3-month id. Any left
    blank → that Price auto-creates from the amount in config."""
    if interval == "yearly":
        return STRIPE_PRICE_YEARLY
    if interval == "monthly":
        return STRIPE_PRICE_MONTHLY
    if interval == "quarterly":
        return STRIPE_PRICE_QUARTERLY
    return ""


def currency_for_country(country: str) -> str:
    return _COUNTRY_CURRENCY.get((country or "").upper(), "USD")


# --- Base currency for NEW checkouts --------------------------------------
# Stripe Adaptive Pricing only converts a price whose currency is one of your
# SETTLEMENT currencies. A Thailand account settles in THB, so the base price
# must be THB — Stripe then presents/charges each buyer in their own local
# currency, converting from THB. Change via env only if your settlement currency
# changes; setting BASE_CURRENCY=USD reverts to the previous behaviour.
BASE_CURRENCY = os.environ.get("BASE_CURRENCY", "THB").upper()
if BASE_CURRENCY not in SUPPORTED_CURRENCIES:
    BASE_CURRENCY = "USD"

# Amount (in the currency's smallest unit) used ONLY when auto-creating a base
# price and no explicit Stripe Price id is set. Monthly derives from the CURRENT
# monthly price; yearly is fixed. Override per
# market via env, e.g. PRICE_MONTHLY_THB_AMOUNT=52500 (satang → ฿525.00).
def base_amount(interval: str, currency: str, now=None) -> int:
    currency = normalize_currency(currency)
    if interval == "monthly":
        default = _monthly_minor_units(currency, now)
    elif interval == "quarterly":
        default = _QUARTERLY_MINOR.get(currency, _QUARTERLY_MINOR["USD"])
    else:
        default = _YEARLY_MINOR.get(currency, _YEARLY_MINOR["USD"])
    try:
        return int(os.environ.get(f"PRICE_{interval.upper()}_{currency}_AMOUNT", default))
    except ValueError:
        return default


# Explicit per-currency prices attached to the base Price via Stripe
# `currency_options`. These OVERRIDE Adaptive Pricing for the listed currencies,
# so customers there pay THIS EXACT amount, while Adaptive Pricing converts the
# base for every OTHER currency. Monthly amounts follow the CURRENT price
#; yearly is fixed. Env-overridable per market.
def price_currency_options(interval: str, base_currency: str, now=None) -> dict:
    """Explicit per-currency amounts for `interval`, EXCLUDING the base currency
    (Stripe rejects a currency_option equal to the price's own currency)."""
    base = normalize_currency(base_currency)
    if interval == "monthly":
        amounts = {c: _monthly_minor_units(c, now) for c in ("USD", "EUR", "GBP")}
    elif interval == "quarterly":
        amounts = {"USD": 5000, "EUR": 5000, "GBP": 4200}
    else:
        amounts = {"USD": 12500, "EUR": 12500, "GBP": 10500}
    out = {}
    for cur, amt in amounts.items():
        if cur == base:
            continue
        try:
            out[cur] = int(os.environ.get(f"PRICE_{interval.upper()}_{cur}_AMOUNT", amt))
        except ValueError:
            out[cur] = amt
    return out


def base_display() -> dict:
    """Monthly/yearly display strings for the BASE_CURRENCY (shown pre-checkout)."""
    disp = currency_display()
    d = disp.get(BASE_CURRENCY, disp["USD"])
    return {"symbol": d["symbol"], "monthly": d["monthly"],
            "quarterly": d.get("quarterly"), "yearly": d["yearly"]}


def currency_display(now=None) -> dict:
    """Per-currency symbol + monthly/yearly display strings for the UI. Monthly
    reflects the CURRENT price."""
    syms = {"USD": "$", "THB": "฿", "EUR": "€", "GBP": "£"}
    yearly = {"USD": "$125", "THB": "฿4,375", "EUR": "€125", "GBP": "£105"}
    quarterly = {"USD": "$50", "THB": "฿1,750", "EUR": "€50", "GBP": "£42"}
    out = {}
    for cur, sym in syms.items():
        monthly = _fmt_price(sym, _monthly_minor_units(cur, now) / 100)
        out[cur] = {
            "symbol": sym,
            "monthly": os.environ.get(f"PRICE_MONTHLY_{cur}_DISPLAY", monthly).strip(),
            "quarterly": os.environ.get(f"PRICE_QUARTERLY_{cur}_DISPLAY", quarterly[cur]).strip(),
            "yearly": os.environ.get(f"PRICE_YEARLY_{cur}_DISPLAY", yearly[cur]).strip(),
        }
    return out


def available_currencies() -> list:
    """USD is always offered (it is the universal fallback). THB/EUR/GBP appear
    only when BOTH their monthly & yearly price ids are set, so the displayed
    currency always matches what the customer is actually charged."""
    avail = ["USD"]
    for cur in ("THB", "EUR", "GBP"):
        if stripe_price_id("monthly", cur) and stripe_price_id("yearly", cur):
            avail.append(cur)
    return avail
# Revenue per active subscriber used for MRR in the admin analytics.
MRR_PER_SUBSCRIBER = float(os.environ.get("MRR_PER_SUBSCRIBER", str(monthly_price_usd())))
APP_BASE_URL = os.environ.get("APP_BASE_URL", "http://localhost:8000").strip()

# --- Transactional email (Resend) ---
# https://resend.com/api-keys — used for email verification & password reset.
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
EMAIL_FROM = os.environ.get("EMAIL_FROM", "Caloria <onboarding@resend.dev>").strip()
# Optional Reply-To — a real, monitored inbox. Replies to a noreply@ sender
# bounce; a working Reply-To both feels personal and helps deliverability.
EMAIL_REPLY_TO = os.environ.get("EMAIL_REPLY_TO", "").strip()
# Version of the Terms/Privacy a user accepts at signup (for consent evidence).
POLICY_VERSION = os.environ.get("POLICY_VERSION", "2026-06-17").strip()
EMAIL_TIMEOUT = int(os.environ.get("EMAIL_TIMEOUT", "15"))
# Shorter per-attempt timeout for emails sent INLINE during a signup/login/resend
# request (verification codes). Keeps the request from hanging if the provider is
# slow, while the send still completes in-request (not a fire-and-forget thread
# that a suspended instance could drop). Normal sends return in well under 1s.
EMAIL_TIMEOUT_INTERACTIVE = int(os.environ.get("EMAIL_TIMEOUT_INTERACTIVE", "8"))
VERIFY_TOKEN_TTL_HOURS = int(os.environ.get("VERIFY_TOKEN_TTL_HOURS", "24"))
# 6-digit email verification code: lifetime and max wrong attempts before it's burned.
VERIFY_CODE_TTL_MINUTES = int(os.environ.get("VERIFY_CODE_TTL_MINUTES", "15"))
VERIFY_CODE_MAX_ATTEMPTS = int(os.environ.get("VERIFY_CODE_MAX_ATTEMPTS", "5"))
RESET_TOKEN_TTL_HOURS = int(os.environ.get("RESET_TOKEN_TTL_HOURS", "1"))
# Password reset now uses a 6-digit code (same UX as email verification).
RESET_CODE_TTL_MINUTES = int(os.environ.get("RESET_CODE_TTL_MINUTES", "15"))
RESET_CODE_MAX_ATTEMPTS = int(os.environ.get("RESET_CODE_MAX_ATTEMPTS", "5"))
# Require a verified email before AI features / premium unlock. Strongly
# recommended for launch (blocks unverified bots from spending OpenAI credits).
REQUIRE_EMAIL_VERIFICATION = os.environ.get("REQUIRE_EMAIL_VERIFICATION", "true").lower() == "true"
# Retention emails (Sunday Reset / midweek / re-engagement / milestone). OFF by
# default — the background scheduler will not auto-send until you opt in.
EMAIL_RETENTION_ENABLED = os.environ.get("EMAIL_RETENTION_ENABLED", "false").lower() == "true"

# --- Bot protection: Cloudflare Turnstile ---
# https://dash.cloudflare.com/?to=/:account/turnstile — site key is public; secret is server-side.
TURNSTILE_SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY", "").strip()
TURNSTILE_SECRET = os.environ.get("TURNSTILE_SECRET", "").strip()
# Also require a Turnstile token on the non-login email endpoints (resend /
# forgot / change-email). OFF by default so it never breaks a flow whose form
# does not render a widget yet; enable once those forms show a challenge.
TURNSTILE_PROTECT_EMAIL = os.environ.get("TURNSTILE_PROTECT_EMAIL", "false").lower() == "true"
# Fail CLOSED if Turnstile is required but not configured/valid. When true, a
# missing secret or an invalid token makes verify() return False (requests are
# rejected) instead of silently passing — so a dropped TURNSTILE_SECRET in
# production can never silently disable bot protection. OFF by default to keep
# local dev frictionless; set true in production once the keys are in place.
REQUIRE_TURNSTILE = os.environ.get("REQUIRE_TURNSTILE", "false").lower() == "true"

# --- Abuse protection: outbound auth-email limits (ALL env-configurable) ---
# Per-recipient code-email gate: at most one send per cooldown, capped per hour.
# Keyed on the submitted address (case/space-insensitive), so it reveals nothing
# about whether an account exists.
VERIFY_EMAIL_COOLDOWN_SEC = int(os.environ.get("VERIFY_EMAIL_COOLDOWN_SEC", "60"))
VERIFY_EMAIL_HOURLY_MAX   = int(os.environ.get("VERIFY_EMAIL_HOURLY_MAX", "3"))
RESET_EMAIL_COOLDOWN_SEC  = int(os.environ.get("RESET_EMAIL_COOLDOWN_SEC", "60"))
RESET_EMAIL_HOURLY_MAX    = int(os.environ.get("RESET_EMAIL_HOURLY_MAX", "3"))
# Per-IP cap on verification-related requests (signup / resend / forgot /
# change-email), across a short and an hourly window. Shared bucket so an IP
# can't round-robin endpoints to multiply its budget.
EMAIL_REQ_PER_IP_SHORT      = int(os.environ.get("EMAIL_REQ_PER_IP_SHORT", "5"))      # events
EMAIL_REQ_PER_IP_SHORT_WIN  = int(os.environ.get("EMAIL_REQ_PER_IP_SHORT_WIN", "600"))  # 10 min
EMAIL_REQ_PER_IP_HOUR       = int(os.environ.get("EMAIL_REQ_PER_IP_HOUR", "10"))      # events / hour
# Native-app verification start (app-secret gated, but still per-IP capped).
APP_VERIFY_PER_IP_HOUR      = int(os.environ.get("APP_VERIFY_PER_IP_HOUR", "10"))     # events / hour
# GLOBAL circuit breaker — the backstop that survives IP rotation and fresh
# attacker addresses (per-IP / per-recipient gates can't see global volume).
# 0 disables a cap. The kill switch blocks ALL auth-code emails instantly.
AUTH_EMAIL_KILL_SWITCH = os.environ.get("AUTH_EMAIL_KILL_SWITCH", "false").lower() == "true"
AUTH_EMAIL_HOURLY_MAX  = int(os.environ.get("AUTH_EMAIL_HOURLY_MAX", "300"))
AUTH_EMAIL_DAILY_MAX   = int(os.environ.get("AUTH_EMAIL_DAILY_MAX", "2000"))

# --- Sessions / CORS / proxy ---
SESSION_TTL_DAYS = int(os.environ.get("SESSION_TTL_DAYS", "30"))
# Lock CORS to your frontend origin. When ALLOWED_ORIGIN isn't set explicitly we
# default to APP_BASE_URL (your production site) rather than a wildcard, so a
# correctly-configured deployment is locked to the real domain out of the box.
# Set ALLOWED_ORIGIN="*" explicitly only for local/dev use.
# A COMMA-SEPARATED list is supported so the live site AND a preview deployment
# can both call the same backend. Entries may include a WILDCARD subdomain so a
# staging URL doesn't have to be hard-coded — e.g.
#   ALLOWED_ORIGIN="https://caloriaclub.com,https://*.netlify.app"
# matches any <anything>.netlify.app origin (Netlify assigns random subdomains).
ALLOWED_ORIGIN = (os.environ.get("ALLOWED_ORIGIN", "").strip()
                  or APP_BASE_URL.rstrip("/"))
ALLOWED_ORIGINS = {o.strip().rstrip("/") for o in ALLOWED_ORIGIN.split(",") if o.strip()}


def _origin_matches(origin: str, pattern: str) -> bool:
    """Exact match, or a single-wildcard host pattern like https://*.netlify.app
    (prefix + suffix must both match, and the suffix must be dotted so
    'https://*.netlify.app' can never match 'https://evilnetlify.app')."""
    if pattern == origin:
        return True
    if "*" in pattern:
        prefix, _, suffix = pattern.partition("*")
        return (origin.startswith(prefix) and origin.endswith(suffix)
                and len(origin) >= len(prefix) + len(suffix))
    return False


def cors_origin_for(request_origin: str) -> str:
    """Which Access-Control-Allow-Origin to return for this request. Reflects the
    caller's Origin when it matches an allow-listed entry (exact or wildcard);
    otherwise falls back to the first configured origin. '*' allows any (dev)."""
    if "*" in ALLOWED_ORIGINS:
        return "*"
    ro = (request_origin or "").rstrip("/")
    if ro and any(_origin_matches(ro, pat) for pat in ALLOWED_ORIGINS):
        return request_origin
    return ALLOWED_ORIGIN.split(",")[0].strip()
# Trust X-Forwarded-For (only enable behind a reverse proxy you control).
TRUST_PROXY = os.environ.get("TRUST_PROXY", "false").lower() == "true"

# --- Server ---
# Bind 0.0.0.0 so cloud hosts (Render, etc.) can route traffic to the container.
# PORT is the platform-standard env var (Render injects it); CALORIA_PORT and the
# 8787 default keep local development unchanged.
HOST = os.environ.get("CALORIA_HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", os.environ.get("CALORIA_PORT", "8787")))
DB_PATH = os.environ.get("CALORIA_DB", str(Path(__file__).resolve().parent / "caloria.db"))

OPENAI_TIMEOUT = int(os.environ.get("OPENAI_TIMEOUT", "90"))
USDA_TIMEOUT = int(os.environ.get("USDA_TIMEOUT", "20"))
LOW_CONFIDENCE_THRESHOLD = float(os.environ.get("LOW_CONFIDENCE_THRESHOLD", "0.6"))

# No free tier: unpaid accounts get ZERO AI access (no free scans/messages).
FREE_SCAN_LIMIT = int(os.environ.get("FREE_SCAN_LIMIT", "0"))

# --- Premium monthly usage caps (INTERNAL — never shown to users) ---
# Cost / abuse / stability safeguard. Enforced server-side only; the UI never
# displays counters, quotas, or remaining usage. Admins can raise these per user
# at runtime (see usage.py) without code changes.
PREMIUM_SCAN_LIMIT = int(os.environ.get("PREMIUM_SCAN_LIMIT", "100"))
PREMIUM_COACH_LIMIT = int(os.environ.get("PREMIUM_COACH_LIMIT", "100"))

# Optional outbound owner-alert webhook (Slack/Discord/email-relay/etc.). If set,
# threshold alerts (50/75/90/100%) are POSTed here as JSON. Always logged + stored
# regardless. Leave blank to rely on the admin dashboard + server log only.
ALERT_WEBHOOK_URL = os.environ.get("ALERT_WEBHOOK_URL", "").strip()

# --- Developer / admin testing mode ---
# DEV_UNLIMITED=true grants EVERY account full premium access with no paywall,
# no Stripe, no usage limits — for local testing/owner use. Defaults off so
# production stays gated. ADMIN_EMAILS is a comma-separated allowlist of
# accounts that are always premium even when DEV_UNLIMITED is off.
DEV_UNLIMITED = os.environ.get("DEV_UNLIMITED", "false").lower() == "true"
ADMIN_EMAILS = {
    e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()
}

# Standard paywall free trial. 3 = both standard plans (Monthly $19.99, Yearly $99)
# grant a 3-day free trial to eligible NEW subscribers; 0 disables it entirely.
# Promotional (Lucky Wheel) checkouts ALWAYS bypass the trial — the $12.99 / $49.99
# first period is charged immediately (see billing.create_checkout grant_trial).
TRIAL_DAYS = int(os.environ.get("TRIAL_DAYS", "3"))

# Cross-account trial-abuse enforcement mode for the card-fingerprint guard.
# DEFAULT false = LOG-ONLY: repeated card fingerprints are detected, recorded and
# logged, but NO subscription is canceled, NO trial ended, NO charge made — so the
# guard can be observed safely against live traffic before it acts. Set to true to
# ENFORCE (cancel a reused-card trial with no charge). The account-level one-trial
# guard (trial_eligible) is ALWAYS active regardless of this flag.
TRIAL_FINGERPRINT_ENFORCE = os.environ.get("TRIAL_FINGERPRINT_ENFORCE", "false").lower() == "true"

# Trial launch cutoff. ONLY accounts created on/after this UTC timestamp can ever
# be offered the 3-day trial. Every pre-existing account — including users who
# registered earlier but NEVER subscribed — is charged immediately with NO trial
# (owner rule: only genuinely new, post-launch accounts receive the free trial).
# Accepts "YYYY-MM-DD" or "YYYY-MM-DD HH:MM:SS". Override per deploy if the exact
# launch moment differs. Empty string disables the date gate (not recommended).
TRIAL_LAUNCH_AT = os.environ.get("TRIAL_LAUNCH_AT", "2026-11-03").strip()

# --- Founding Member badge (private launch) ---
# The private invite list: accounts that sign up (or log in) with one of these
# emails receive a PERMANENT Founding Member badge. Paste the invited emails
# here, comma-separated — that is how you "mark" invited users. Case/spacing
# insensitive. The badge, once granted, is stored in the DB and never revoked
# automatically, even if the email is later removed from this list.
FOUNDING_MEMBER_EMAILS = {
    e.strip().lower() for e in os.environ.get("FOUNDING_MEMBER_EMAILS", "").split(",") if e.strip()
}
# Hard cutoff (UTC, YYYY-MM-DD). After this day ends, the badge can NEVER be
# auto-granted again — the private launch is closed forever. Blank = no cutoff.
FOUNDING_MEMBER_DEADLINE = os.environ.get("FOUNDING_MEMBER_DEADLINE", "").strip()


def founding_window_open() -> bool:
    """True while new Founding Member badges may still be granted. Enforces the
    private-launch cutoff so the badge is genuinely unobtainable afterwards."""
    if not FOUNDING_MEMBER_DEADLINE:
        return True
    import datetime
    try:
        deadline = datetime.datetime.strptime(FOUNDING_MEMBER_DEADLINE, "%Y-%m-%d")
    except ValueError:
        return True  # misconfigured date must not silently close the window
    # Allowed through the END of the deadline day (UTC).
    return datetime.datetime.utcnow() <= deadline + datetime.timedelta(days=1)

# Server-side secret for hashing/session salting. Stable across restarts if set.
APP_SECRET = os.environ.get("APP_SECRET", "").strip() or secrets.token_hex(32)

# --- Apple StoreKit 2 verification (appstore.py) ----------------------------
# The iOS bundle id that a signed transaction must match.
APP_BUNDLE_ID = os.environ.get("APP_BUNDLE_ID", "com.caloriaclub.app").strip()
# Apple Root CA G3 used to PIN the signed-transaction certificate chain. Provide the
# PEM via env (APPLE_ROOT_CA_G3_PEM) or drop the file in the repo and point to it with
# APPLE_ROOT_CA_G3_FILE (download: https://www.apple.com/certificateauthority/).
# If NEITHER is set, verification fails closed and no IAP grant is issued.
APPLE_ROOT_CA_G3_PEM  = os.environ.get("APPLE_ROOT_CA_G3_PEM", "")
APPLE_ROOT_CA_G3_FILE = os.environ.get(
    "APPLE_ROOT_CA_G3_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "AppleRootCA-G3.pem"),
).strip()


def _is_placeholder(v: str) -> bool:
    """True for obvious unset/placeholder secret values (e.g. 'sk-REPLACE...')."""
    low = (v or "").lower()
    return (not v) or low.startswith("sk-replace") or "your_key" in low or "replace" in low

def openai_ready() -> bool:
    # A non-empty key isn't enough — reject the shipped placeholder so the app
    # honestly reports AI as NOT configured instead of failing with 401s.
    return bool(OPENAI_API_KEY) and not _is_placeholder(OPENAI_API_KEY)


# --- Caloria Starter (entry plan, new users only) ---------------------------
# A $11.99 one-month, NON-RENEWING entry plan with the basic app but NO AI
# (Meal Scan / AI Coach). Requires an explicit Stripe Price id for the $11.99
# recurring-monthly product; Starter is offered only when this is configured.
STARTER_PRICE_USD     = float(os.environ.get("STARTER_PRICE_USD", "11.99"))
STARTER_PRICE_DISPLAY = f"${STARTER_PRICE_USD:.2f}"
STRIPE_PRICE_STARTER  = os.environ.get("STRIPE_PRICE_STARTER", "").strip()
# Caloria Starter is DISCONTINUED as a public option (off by default). Existing
# Starter subscribers are unaffected; only new Starter checkouts are blocked.
STARTER_ENABLED       = os.environ.get("STARTER_ENABLED", "false").lower() == "true"


# --- Lucky Wheel promotion (new visitors) -----------------------------------
# A 5-second popup where an eligible NEW visitor spins a weighted wheel and wins a
# discounted FIRST billing period on one plan, then renews at the regular price.
# The backend decides the prize (weighted, secure) and the discount is applied via
# a Stripe `duration: once` coupon — so only the first invoice is discounted and
# every renewal bills the full recurring price. The regular $19.99 monthly + its
# 3-day trial are UNTOUCHED; promotional checkouts simply bypass the trial.
WHEEL_ENABLED = os.environ.get("WHEEL_ENABLED", "true").lower() == "true"

# Win-weights (odds of each prize). TWO outcomes only (unified model): monthly 70%,
# yearly 30%. Secure weighted selection on the BACKEND — never a frontend RNG,
# never equal odds. These are the odds of WINNING each prize, distinct from the
# per-plan discount. (quarterly is retired → weight 0 and dropped from the order.)
def _wheel_weight(prize: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(f"WHEEL_WEIGHT_{prize.upper()}", default)))
    except ValueError:
        return default

WHEEL_WEIGHTS = {
    "monthly":   _wheel_weight("monthly", 70),
    "yearly":    _wheel_weight("yearly", 30),
}
# Prize display order on the wheel + priority order. Only the two live prizes.
WHEEL_PRIZE_ORDER = ("yearly", "monthly")

# A won offer is valid for this many hours before it expires (re-validated on the
# backend at checkout). 0 = NEVER expires — the won prize is preserved on the
# account permanently until it is redeemed (unified-model requirement).
WHEEL_OFFER_TTL_HOURS = int(os.environ.get("WHEEL_OFFER_TTL_HOURS", "0"))

# Promo discounts (first billing period only) applied as Stripe `duration: once`
# coupons, auto-minted from these settings and cached per key-mode in the kv table.
# Unified model — both use fixed USD amount_off so the first charge is EXACT:
#   • Monthly : $7.00 off → $19.99 → exactly $12.99 first month
#   • Yearly  : $49.01 off → $99.00 → exactly $49.99 first year
# (amount_off is currency-pinned to USD, so run with BASE_CURRENCY=USD.)
PROMO_MONTHLY_AMOUNT_OFF_CENTS = int(os.environ.get("PROMO_MONTHLY_AMOUNT_OFF_CENTS", "700"))
PROMO_YEARLY_AMOUNT_OFF_CENTS  = int(os.environ.get("PROMO_YEARLY_AMOUNT_OFF_CENTS", "4901"))

# Explicit Stripe Coupon ids (recommended for production). If you created the three
# `duration: once` coupons by hand in the Stripe Dashboard, paste their ids here and
# the backend uses THEM — it will NOT auto-create its own (no duplicates). Leave a
# value blank to have the backend auto-mint that coupon from the PROMO_* settings
# above. The coupon's discount must match the plan: monthly $7.99 USD amount_off
# ($19.99 → $12), yearly $49.01 USD amount_off ($99 → $49.99). Both MUST be in USD.
STRIPE_COUPON_YEARLY    = os.environ.get("STRIPE_COUPON_YEARLY", "").strip()
STRIPE_COUPON_MONTHLY   = os.environ.get("STRIPE_COUPON_MONTHLY", "").strip()


def explicit_coupon_id(prize: str) -> str:
    """Return a hand-configured Stripe Coupon id for a wheel prize, or '' to let the
    backend auto-mint one. Lets you wire the coupons you created manually in Stripe
    to the app instead of having it create duplicates."""
    return {
        "yearly":  STRIPE_COUPON_YEARLY,
        "monthly": STRIPE_COUPON_MONTHLY,
    }.get((prize or "").lower(), "")


# Apple StoreKit / RevenueCat product ids per wheel prize (iOS redeems the won
# prize through In-App Purchase, NOT a Stripe coupon). Each wheel product carries
# its OWN introductory offer in App Store Connect (monthly: $12.99 pay-up-front 1 mo;
# yearly: $49.99 pay-up-front 1 yr) and renews at the standard price. Standard
# (non-wheel) products below grant the 3-day free trial instead.
IOS_PRODUCTS = {
    "standard_monthly": "com.caloriaclub.premium.monthly",
    "standard_yearly":  "com.caloriaclub.premium.yearly",
    "wheel_monthly":    "com.caloriaclub.premium.monthly.wheel",
    "wheel_yearly":     "com.caloriaclub.premium.yearly.wheel",
}
WHEEL_IOS_PRODUCT = {
    "monthly": IOS_PRODUCTS["wheel_monthly"],
    "yearly":  IOS_PRODUCTS["wheel_yearly"],
}


def wheel_ios_product(prize: str) -> str:
    """Apple product id to present/redeem for a won wheel prize, or '' if none."""
    return WHEEL_IOS_PRODUCT.get((prize or "").lower(), "")


def wheel_prize_config(prize: str) -> dict:
    """Regular + promotional USD prices and the coupon spec for a wheel prize.
    Prices are in whole-USD-cents; the coupon is applied once at checkout so the
    FIRST invoice is discounted and every renewal bills the regular amount. Both
    live prizes use a fixed USD amount_off so the first charge is exact."""
    prize = (prize or "").lower()
    if prize == "yearly":
        regular = int(round(YEARLY_PRICE_USD * 100))
        off = PROMO_YEARLY_AMOUNT_OFF_CENTS
        return {"prize": "yearly", "interval": "yearly",
                "regular_cents": regular,
                "promo_cents": max(0, regular - off),
                "coupon": {"amount_off": off, "currency": "usd"},
                "ios_product": wheel_ios_product("yearly")}
    if prize == "monthly":
        regular = int(round(MONTHLY_PRICE_USD_BASE * 100))
        off = PROMO_MONTHLY_AMOUNT_OFF_CENTS
        return {"prize": "monthly", "interval": "monthly",
                "regular_cents": regular,
                "promo_cents": max(0, regular - off),
                "coupon": {"amount_off": off, "currency": "usd"},
                "ios_product": wheel_ios_product("monthly")}
    raise ValueError(f"unknown wheel prize: {prize!r}")


def wheel_ready() -> bool:
    """True when the wheel is enabled and at least one prize has positive odds."""
    return bool(WHEEL_ENABLED) and sum(WHEEL_WEIGHTS.values()) > 0


def starter_ready() -> bool:
    """Starter can be offered only when Stripe is configured AND a Starter Price
    id is set (we never auto-create the Starter price) AND it's enabled.

    Caloria Starter has been discontinued as a public purchase option. It is OFF
    by default (STARTER_ENABLED=false); set STARTER_ENABLED=true to re-enable.
    This gates only NEW purchases — existing Starter subscribers keep their plan
    and entitlements untouched (that logic lives in auth.tier/has_ai)."""
    return bool(STARTER_ENABLED and STRIPE_SECRET_KEY and STRIPE_PRICE_STARTER)


def stripe_ready() -> bool:
    return bool(STRIPE_SECRET_KEY)


# Native iOS app client gate: when set, the /api/app/* endpoints require this
# value in the X-Caloria-App header (keeps random web callers out; the app ships
# it). Leave blank in dev to keep them open.
APP_CLIENT_SECRET = os.environ.get("APP_CLIENT_SECRET", "").strip()


def revenuecat_ready() -> bool:
    """Server can verify purchases + trust webhooks once the secret key is set."""
    return bool(REVENUECAT_SECRET_KEY)


def email_ready() -> bool:
    return bool(RESEND_API_KEY)


def turnstile_ready() -> bool:
    return bool(TURNSTILE_SECRET and TURNSTILE_SITE_KEY)


# --- AI Coach photo attachments (cost-aware) --------------------------------
# Images route through the existing vision-capable model (OPENAI_VISION_MODEL,
# default gpt-4o-mini) with "low" detail. We downscale + re-encode server-side
# so the longest side is <= COACH_IMAGE_MAX_DIM and quality is bounded, keeping
# image tokens (and cost) low. The client also compresses before upload.
COACH_IMAGE_MAX_DIM   = int(os.environ.get("COACH_IMAGE_MAX_DIM", "768"))
COACH_IMAGE_QUALITY   = int(os.environ.get("COACH_IMAGE_QUALITY", "72"))
# Hard cap on the RAW decoded bytes we accept before optimizing (server-side
# guard; the client sends ~100–250 KB after its own resize).
COACH_IMAGE_MAX_BYTES = int(os.environ.get("COACH_IMAGE_MAX_BYTES", str(6 * 1024 * 1024)))


# --- Winter Arc (seasonal layer) -------------------------------------------
# A single source of truth for the seasonal experience. Everything is a plain
# env-overridable flag so the whole layer can be switched on/off without code
# changes, and disabling it never touches stored user progress.
WINTER_ARC_ENABLED     = os.environ.get("WINTER_ARC_ENABLED", "true").lower() == "true"
WINTER_ARC_SHOW_CARD   = os.environ.get("WINTER_ARC_SHOW_CARD", "true").lower() == "true"
WINTER_ARC_SNOW        = os.environ.get("WINTER_ARC_SNOW", "true").lower() == "true"
WINTER_ARC_ANIMATIONS  = os.environ.get("WINTER_ARC_ANIMATIONS", "true").lower() == "true"
# First calendar day is available immediately on START; a new day unlocks each
# calendar day thereafter. This is the campaign *content* version, not a date.
WINTER_ARC_VERSION     = os.environ.get("WINTER_ARC_VERSION", "2026-winter-1").strip()
WINTER_ARC_DAYS        = 30
# Email launch campaign id (ledger key) + test recipients (comma-separated).
WINTER_ARC_CAMPAIGN_ID = os.environ.get("WINTER_ARC_CAMPAIGN_ID", "winter_arc_2026_launch").strip()
WINTER_ARC_TEST_EMAILS = {
    e.strip().lower() for e in os.environ.get("WINTER_ARC_TEST_EMAILS", "").split(",") if e.strip()
}


# --- Winter Update marketing broadcast (winter_update_email.py) -------------
# A one-off re-engagement campaign to the whole eligible user base. OFF by
# default: the real send is refused unless WINTER_UPDATE_ENABLED=true (and email
# is configured). In test mode the send is restricted to WINTER_UPDATE_TEST_EMAILS
# (falls back to the Winter Arc test inbox list) so nothing can escape in testing.
WINTER_UPDATE_ENABLED     = os.environ.get("WINTER_UPDATE_ENABLED", "false").lower() == "true"
WINTER_UPDATE_CAMPAIGN_ID = os.environ.get("WINTER_UPDATE_CAMPAIGN_ID", "winter_update_2026").strip()
WINTER_UPDATE_TEST_EMAILS = {
    e.strip().lower()
    for e in os.environ.get("WINTER_UPDATE_TEST_EMAILS", os.environ.get("WINTER_ARC_TEST_EMAILS", "")).split(",")
    if e.strip()
}


# --- Recovery & conversion emails (lead / abandoned-checkout / incomplete-reg) ---
# A background daemon (recovery.py) nudges people who dropped out of the funnel.
# OFF by default: nothing sends until RECOVERY_EMAILS_ENABLED=true AND a Resend key
# is configured. While testing, set RECOVERY_TEST_EMAILS to your own inbox — the
# scheduler then only emails those addresses, so nothing can escape.
RECOVERY_EMAILS_ENABLED = os.environ.get("RECOVERY_EMAILS_ENABLED", "false").lower() == "true"
RECOVERY_TEST_EMAILS = {
    e.strip().lower() for e in os.environ.get("RECOVERY_TEST_EMAILS", "").split(",") if e.strip()
}
# Delay (minutes) before each email becomes due, measured from the relevant event.
RECOVERY_EMAIL_A_MINUTES = int(os.environ.get("RECOVERY_EMAIL_A_MINUTES", "30"))  # email captured, no account
RECOVERY_EMAIL_B_MINUTES = int(os.environ.get("RECOVERY_EMAIL_B_MINUTES", "60"))  # abandoned checkout
RECOVERY_EMAIL_C_MINUTES = int(os.environ.get("RECOVERY_EMAIL_C_MINUTES", "60"))  # registered, not verified
# A candidate older than this (hours) is stale — we stop trying so we never email
# someone days later about a long-forgotten session.
RECOVERY_MAX_AGE_HOURS = int(os.environ.get("RECOVERY_MAX_AGE_HOURS", "72"))
# Scheduler cadence + a hard per-tick send ceiling (Resend reputation guard).
RECOVERY_TICK_SECONDS = int(os.environ.get("RECOVERY_TICK_SECONDS", "300"))
RECOVERY_MAX_PER_TICK = int(os.environ.get("RECOVERY_MAX_PER_TICK", "50"))


def recovery_ready() -> bool:
    """The recovery daemon only auto-sends when explicitly enabled AND email works."""
    return bool(RECOVERY_EMAILS_ENABLED and email_ready())


def winter_arc_public() -> dict:
    """Seasonal flags safe to expose to the frontend via /api/config."""
    return {
        "enabled": WINTER_ARC_ENABLED,
        "show_card": WINTER_ARC_ENABLED and WINTER_ARC_SHOW_CARD,
        "snow": WINTER_ARC_ENABLED and WINTER_ARC_SNOW,
        "animations": WINTER_ARC_ENABLED and WINTER_ARC_ANIMATIONS,
        "days": WINTER_ARC_DAYS,
        "version": WINTER_ARC_VERSION,
    }


# --- Apple Push Notifications (APNs) — USER-FACING push (distinct from App Store
# Server Notifications V2, which are IAP webhooks). Token-based auth with a .p8 key.
APNS_KEY_ID   = os.environ.get("APNS_KEY_ID", "").strip()       # 10-char Key ID from Apple Developer → Keys
APNS_TEAM_ID  = os.environ.get("APNS_TEAM_ID", "").strip()      # 10-char Apple Developer Team ID
APNS_BUNDLE_ID = os.environ.get("APNS_BUNDLE_ID", "com.caloriaclub.app").strip()  # apns-topic
APNS_USE_SANDBOX = os.environ.get("APNS_USE_SANDBOX", "true").lower() == "true"   # dev/TestFlight = sandbox host
# The .p8 private key: prefer a Render Secret File path; fall back to raw PEM in an env var.
APNS_PRIVATE_KEY_FILE = os.environ.get("APNS_PRIVATE_KEY_FILE", "").strip()
APNS_PRIVATE_KEY      = os.environ.get("APNS_PRIVATE_KEY", "").strip()


def apns_private_key_pem() -> str:
    """Return the .p8 PEM contents from the Secret File (preferred) or the env var."""
    if APNS_PRIVATE_KEY_FILE:
        try:
            with open(APNS_PRIVATE_KEY_FILE, "r", encoding="utf-8") as f:
                return f.read()
        except OSError as e:
            print(f"[caloria][apns] could not read APNS_PRIVATE_KEY_FILE: {e}")
            return ""
    return APNS_PRIVATE_KEY


def apns_ready() -> bool:
    """True only when every APNs credential is present (so we never half-send)."""
    return bool(APNS_KEY_ID and APNS_TEAM_ID and APNS_BUNDLE_ID and apns_private_key_pem())


# --- Automated PUSH retention engine (pushengine.py) ---------------------------
# A background daemon evaluates each user's real activity and sends personalized,
# behavior-based notifications (daily motivation, meal/workout reminders, streaks,
# feature discovery, subscription retention). It reuses the APNs infra above.
#
# OFF by default: NOTHING auto-sends to real users until PUSH_CAMPAIGNS_ENABLED=true
# AND APNs is configured. While testing, set PUSH_TEST_USER_IDS to your own user id(s)
# — the scheduler then only targets those users, so nothing can escape to real users.
PUSH_CAMPAIGNS_ENABLED = os.environ.get("PUSH_CAMPAIGNS_ENABLED", "false").lower() == "true"
PUSH_TEST_USER_IDS = {
    int(x) for x in os.environ.get("PUSH_TEST_USER_IDS", "").replace(" ", "").split(",") if x.strip().isdigit()
}
# Scheduler cadence + hard per-tick ceiling (APNs reputation / safety guard).
PUSH_TICK_SECONDS   = int(os.environ.get("PUSH_TICK_SECONDS", "900"))   # evaluate every 15 min
PUSH_MAX_PER_TICK   = int(os.environ.get("PUSH_MAX_PER_TICK", "200"))   # notifications sent per tick
# GLOBAL anti-spam limits per user, across ALL categories (not just marketing):
#   • at most PUSH_MAX_PER_DAY notifications in a rolling 24h, and
#   • at least PUSH_MIN_GAP_MINUTES between any two notifications.
# Essential, time-critical notices (trial ending) are exempt. Manual test/debug sends
# do NOT count toward these limits. This is what prevents every-15-minutes spam.
PUSH_MAX_PER_DAY     = int(os.environ.get("PUSH_MAX_PER_DAY", "4"))
PUSH_MIN_GAP_MINUTES = int(os.environ.get("PUSH_MIN_GAP_MINUTES", "180"))  # 3h between pushes
# At most this many MARKETING/motivational pushes per user per local day
# (daily_motivation + feature_discovery + subscription_retention count as marketing;
# meal/workout reminders and streak/achievement celebrations do not).
PUSH_MAX_MARKETING_PER_DAY = int(os.environ.get("PUSH_MAX_MARKETING_PER_DAY", "2"))
# Default IANA timezone when a user hasn't reported one (used for local scheduling).
PUSH_DEFAULT_TZ = os.environ.get("PUSH_DEFAULT_TZ", "America/New_York").strip() or "America/New_York"
# Default notification tone (copy personality) for new users: sweet | sassy | roast.
# Sassy & Funny is the product default.
PUSH_DEFAULT_TONE = (os.environ.get("PUSH_DEFAULT_TONE", "sassy").strip().lower() or "sassy")
# Default quiet-hours window (local hours, [start, end) wrapping midnight). A user's
# stored push_prefs override these.
PUSH_QUIET_START = int(os.environ.get("PUSH_QUIET_START", "21"))
PUSH_QUIET_END   = int(os.environ.get("PUSH_QUIET_END", "8"))
# Default suggested send times (local hour) per schedule slot. Each is only sent
# when its trigger is actually relevant for the user (see pushengine.py).
PUSH_TIME_MORNING   = int(os.environ.get("PUSH_TIME_MORNING", "9"))    # daily motivation
PUSH_TIME_BREAKFAST = int(os.environ.get("PUSH_TIME_BREAKFAST", "8"))   # 8:30 breakfast meal nudge
PUSH_TIME_MIDDAY    = int(os.environ.get("PUSH_TIME_MIDDAY", "12"))    # 12:30 lunch meal nudge (minute below)
PUSH_TIME_DINNER    = int(os.environ.get("PUSH_TIME_DINNER", "18"))    # 18:30 dinner meal nudge
PUSH_TIME_EVENING   = int(os.environ.get("PUSH_TIME_EVENING", "17"))   # 17:30 workout (minute below)
PUSH_TIME_CHECKIN   = int(os.environ.get("PUSH_TIME_CHECKIN", "20"))   # 20:30 evening check-in
PUSH_TIME_COACH     = int(os.environ.get("PUSH_TIME_COACH", "19"))     # 19:00 AI Coach check-in
# Hydration reminders — up to three gentle, evenly spaced water nudges in waking hours.
# These are time-based only (the app has no water-intake log), and still respect the
# user's quiet hours + the Hydration toggle.
PUSH_TIME_HYDRATE_1 = int(os.environ.get("PUSH_TIME_HYDRATE_1", "10"))  # mid-morning
PUSH_TIME_HYDRATE_2 = int(os.environ.get("PUSH_TIME_HYDRATE_2", "14"))  # early afternoon
PUSH_TIME_HYDRATE_3 = int(os.environ.get("PUSH_TIME_HYDRATE_3", "16"))  # late afternoon


def push_campaigns_ready() -> bool:
    """The retention daemon only auto-sends when explicitly enabled AND APNs works."""
    return bool(PUSH_CAMPAIGNS_ENABLED and apns_ready())
