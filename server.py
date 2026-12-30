"""Caloria API server (Python stdlib only).

Auth:     POST /api/auth/signup | /api/auth/login | /api/auth/logout
          GET  /api/me   POST /api/onboarding
Scanning: POST /api/analyze (gated)   POST /api/correct
History:  GET  /api/meals   POST /api/meals   DELETE /api/meals?id=
Planner:  POST /api/mealplan   POST /api/mealplan/meal   POST /api/mealimage
Billing:  POST /api/billing/checkout   POST /api/billing/webhook
Meta:     GET  /api/health | /api/config

Run:  python3 backend/server.py
"""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import account
import admin
import appauth
import appstore
import push
import pushprefs
import aicost
import auth
import insights
import journey
import mailer
import notifications
import ritual
import threading
import billing
import club
import coach
import community
import config
import db
import images
import imagevalid
import leads
import wheel
import learning
import mealplan
import pipeline
import ratelimit
import recovery
import revenuecat
import turnstile
import usage
import vision
import winterarc
import winterarc_email
import winter_update_email
import workout

MAX_BODY = 16 * 1024 * 1024


class Handler(BaseHTTPRequestHandler):
    server_version = "Caloria/2.0"

    # ---- io helpers ----
    def _send(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _cors(self):
        allow = config.cors_origin_for(self.headers.get("Origin", ""))
        self.send_header("Access-Control-Allow-Origin", allow)
        if allow != "*":
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        # Hardening headers on every API response (JSON API — no framing, no sniffing).
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def _send_html(self, code, html):
        body = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _client_ip(self) -> str:
        """Caller IP — trusts X-Forwarded-For only when explicitly behind a proxy."""
        if config.TRUST_PROXY:
            xff = self.headers.get("X-Forwarded-For", "")
            if xff:
                return xff.split(",")[0].strip()
        return self.client_address[0] if self.client_address else "?"

    def _rate_limited(self, bucket: str, ident: str) -> bool:
        """Return True (and send 429) if this (bucket, ident) is over the limit."""
        ok, retry = ratelimit.check(bucket, ident)
        if not ok:
            self.send_response(429)
            self.send_header("Retry-After", str(retry))
            self.send_header("Content-Type", "application/json")
            self._cors()
            self.end_headers()
            self.wfile.write(json.dumps({
                "error": "Too many attempts. Please wait a moment and try again.",
            }).encode())
            return True
        return False

    def _email_throttled(self, action: str, email: str) -> bool:
        """Per-recipient email gate (cooldown + hourly cap). Returns True (and sends
        a clear 429 with Retry-After) when the submitted address has been emailed
        too recently/often. Keyed on the submitted email only, so it reveals nothing
        about whether an account exists."""
        ok, retry = ratelimit.email_gate(action, email)
        if ok:
            return False
        self.send_response(429)
        self.send_header("Retry-After", str(retry))
        self.send_header("Content-Type", "application/json")
        self._cors()
        self.end_headers()
        self.wfile.write(json.dumps({
            "error": f"Please wait {retry} seconds before requesting another code.",
            "retry_after": retry,
        }).encode())
        return True

    def _email_ip_limited(self, ip: str) -> bool:
        """Shared per-IP cap across ALL verification-related endpoints (signup /
        resend / forgot / change-email): a short window + an hourly window. Sends
        429 and returns True when exceeded. Prevents an IP from round-robining
        endpoints to multiply its email budget."""
        return (self._rate_limited("email_req_ip_short", ip)
                or self._rate_limited("email_req_ip_hour", ip))

    def _email_captcha_failed(self, data, ip: str) -> bool:
        """Optional Turnstile check for the non-login email endpoints, gated by
        TURNSTILE_PROTECT_EMAIL (off by default). Sends 400 and returns True on a
        missing/invalid token so no email is sent."""
        if config.TURNSTILE_PROTECT_EMAIL and not turnstile.verify(data.get("captcha_token", ""), ip):
            self._send(400, {"error": "Bot check failed. Please try again."})
            return True
        return False

    def _raw_body(self):
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0 or length > MAX_BODY:
            return b""
        return self.rfile.read(length)

    def _json_body(self):
        raw = self._raw_body()
        if not raw:
            return {}
        parsed = json.loads(raw.decode("utf-8"))
        # Every handler treats the body as a JSON object; a non-dict (list, string,
        # number, null) would raise AttributeError on .get() further down. Reject it
        # here so do_POST turns it into a clean 400 instead of a dropped connection.
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def _user(self):
        """Return the authenticated user row, or None."""
        h = self.headers.get("Authorization", "")
        token = h[7:].strip() if h.lower().startswith("bearer ") else None
        return auth.user_for_token(token)

    def _require_user(self):
        u = self._user()
        if not u:
            self._send(401, {"error": "Please sign in.", "auth": True})
            return None
        return u

    def _is_admin(self, u) -> bool:
        return bool(u) and (u["email"] or "").lower() in config.ADMIN_EMAILS

    def _require_admin(self):
        """Admin-only gate. Returns the user row or None (and 403s) — never leaks."""
        u = self._user()
        if not u or not self._is_admin(u):
            self._send(403, {"error": "forbidden"})
            return None
        return u

    def _require_premium(self, u) -> bool:
        """Hard paywall: only active paid subscribers may use this. Returns True if OK."""
        if auth.is_premium(u):
            return True
        self._send(402, {
            "error": "A Caloria subscription is required to use this feature.",
            "upgrade": True,
        })
        return False

    def _require_ai(self, u) -> bool:
        """AI Meal Scan + AI Coach are PREMIUM-only. Rejects Starter / free BEFORE
        any AI provider call (so a Starter subscriber can't trigger AI cost via a
        direct API request). Returns True only for Premium (and dev/admin)."""
        if auth.has_ai(u):
            return True
        self._send(402, {
            "error": "AI Meal Scan and AI Coach are part of Caloria Premium ($19.99/mo).",
            "upgrade": True, "feature": "ai",
        })
        return False

    # Endpoints reachable WITHOUT an active subscription. Everything else requires
    # active Premium (enforced centrally in every dispatcher below). This list is
    # exactly: signup, login, logout, email verification, password reset, Stripe
    # checkout/webhook/portal — plus the read-only infra the app needs to render
    # the subscription screen itself (health, config, the user's own /api/me and
    # billing status).
    _PUBLIC_PATHS = frozenset({
        "/api/health", "/api/config", "/api/me",
        "/api/auth/signup", "/api/auth/login", "/api/auth/logout",
        "/api/auth/verify-code", "/api/auth/resend", "/api/auth/change-email",
        "/api/auth/forgot", "/api/auth/reset", "/api/auth/reset-check",
        "/api/billing/checkout", "/api/billing/portal",
        "/api/billing/webhook", "/api/billing/status",
        # In-App Purchase (RevenueCat): the webhook is unauthenticated (verified
        # by a shared Authorization secret); /api/iap/sync is reachable by an
        # authenticated-but-not-yet-premium user (it's what MAKES them premium),
        # so it must bypass the premium gate — the handler checks the user itself.
        "/api/revenuecat/webhook", "/api/iap/sync",
        # App Store Server Notifications V2 — Apple POSTs {signedPayload}; the JWS is
        # cryptographically verified (appstore.verify_notification) so no auth header.
        "/api/appstore/notifications",
        # Caloria Club (founding members) — public by design: visitors join with
        # just an email, before they have any account. Rate-limited + deduped.
        "/api/club/join", "/api/club/answers", "/api/club/status", "/api/club/stats",
        "/api/club/unsubscribe",
        # Onboarding reorder: the questionnaire now runs BEFORE account creation, so
        # the results screen computes targets with NO account/login. This endpoint
        # only computes (same nutrition_engine math) and never saves. The answers
        # are attached to the account afterward via the authenticated /api/onboarding.
        "/api/onboarding/preview",
        # Pre-account onboarding leads: the funnel now captures email + assessment
        # BEFORE any account (results shown on-site, account created after payment).
        # No account/session; rate-limited; the lead id is an unguessable token.
        "/api/lead", "/api/lead/resume",
        # NATIVE iOS onboarding (verify-first). App-gated inside the handlers by the
        # X-Caloria-App secret; no Turnstile. The website flow is untouched.
        "/api/app/verify/start", "/api/app/verify/check", "/api/app/register",
        "/api/app/login", "/api/app/iap/grant",
        "/api/app/push/register", "/api/app/push/unregister", "/api/app/push/prefs",
        "/api/app/push/test", "/api/app/push/opened", "/api/app/push/debug",
        "/api/app/active",
        # Winter Arc one-click product-announcement unsubscribe (token-based).
        "/api/winterarc/unsubscribe",
        # Recovery/marketing one-click unsubscribe (token-based, public).
        "/api/recovery/unsubscribe",
        # Lucky Wheel (new visitors, pre-account): spin to win a promotional offer +
        # funnel analytics. No account/session; rate-limited; the redemption id is an
        # unguessable token and the discount is re-validated at checkout.
        "/api/wheel/spin", "/api/wheel/event",
    })

    # Signed-in pre-paywall funnel: reachable by an AUTHENTICATED user who has not
    # yet subscribed. This is the onboarding step (saves the questionnaire profile
    # and computes calorie/macro targets so we can show the personalized results +
    # conversion screen BEFORE asking for payment). It unlocks NO premium feature —
    # every real product endpoint below still requires an active subscription.
    _FUNNEL_PATHS = frozenset({
        "/api/onboarding",
    })

    def _subscription_gate(self, path) -> bool:
        """Central enforcement: every non-public endpoint requires an authenticated
        user with an ACTIVE Premium subscription. Returns True to proceed; otherwise
        sends 401 (not signed in) or 402 (subscription required) and returns False."""
        if path in self._PUBLIC_PATHS:
            return True
        u = self._user()
        if not u:
            self._send(401, {"error": "Please sign in.", "auth": True})
            return False
        # MANDATORY email verification — enforced centrally, BEFORE the onboarding
        # funnel or any premium feature. An unverified account can only reach the
        # handful of _PUBLIC_PATHS above (its own /api/me, verify-code, resend,
        # change-email, logout). There is no app route it can touch until
        # email_verified == true, so verification cannot be bypassed from any client.
        if config.REQUIRE_EMAIL_VERIFICATION and not auth.is_verified(u):
            self._send(403, {
                "error": "Please verify your email to continue.",
                "needs_verification": True,
            })
            return False
        # Onboarding funnel: authentication is enough (no premium yet). Real premium
        # features are NOT in this set and remain gated below.
        if path in self._FUNNEL_PATHS:
            return True
        if not auth.is_premium(u):
            self._send(402, {
                "error": "An active Caloria subscription is required.",
                "subscription_required": True, "upgrade": True,
            })
            return False
        return True

    def _require_verified(self, u) -> bool:
        """Block unverified accounts from cost-bearing features. Returns True if OK."""
        if not config.REQUIRE_EMAIL_VERIFICATION or auth.is_verified(u):
            return True
        self._send(403, {
            "error": "Please verify your email to unlock this feature. "
                     "Check your inbox for the confirmation link.",
            "needs_verification": True,
        })
        return False

    def log_message(self, fmt, *args):
        print(f"[caloria] {self.address_string()} {fmt % args}")

    # ---- method dispatch ----
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if not self._subscription_gate(path):
            return
        if path == "/api/health":
            return self._send(200, {"ok": True})
        if path == "/api/config":
            return self._send(200, {
                "openai_configured": config.openai_ready(),
                "email_configured": config.email_ready(),
                "usda_key": "DEMO_KEY" if config.USDA_API_KEY == "DEMO_KEY" else "configured",
                "stripe_configured": config.stripe_ready(),
                "images_enabled": images.available(),
                "free_scan_limit": config.FREE_SCAN_LIMIT,
                # Product price shown on the marketing page. At Checkout, Stripe
                # presents each buyer their own local currency: exact
                # currency_options amounts for US/EU/UK, Adaptive Pricing converts
                # the base for everywhere else. THB is only the internal settlement
                # currency and is never shown to US/EU/UK customers. All of these
                # derive from config.MONTHLY_PRICE_USD (single source of truth).
                "price_monthly": config.PRICE_MONTHLY_DISPLAY,
                "price_yearly": config.PRICE_YEARLY_DISPLAY,
                # Struck-through "was" anchor + numeric prices so the frontend can
                # render the anchor and compute the yearly savings % dynamically.
                "price_monthly_compare": config.PRICE_MONTHLY_COMPARE_DISPLAY,
                "price_monthly_usd": config.MONTHLY_PRICE_USD,
                "price_yearly_usd": config.YEARLY_PRICE_USD,
                "price_monthly_compare_usd": config.MONTHLY_COMPARE_USD,
                # Unified model: only Monthly $19.99 + Yearly $99 are offered. The
                # 3-month ("quarterly") plan is retired and no longer advertised.
                "trial_days": config.TRIAL_DAYS,
                # Lucky Wheel: enabled flag + display prizes with transparent odds.
                "wheel": wheel.public_config(),
                # Public bits the frontend needs (site key is meant to be public).
                "turnstile_site_key": config.TURNSTILE_SITE_KEY,
                "require_verification": config.REQUIRE_EMAIL_VERIFICATION,
                # In-App Purchase: RevenueCat PUBLIC SDK keys (safe to expose) +
                # whether the server can verify purchases. The native app uses the
                # key matching its platform; the website ignores all of this.
                "revenuecat_apple_key": config.REVENUECAT_APPLE_KEY,
                "revenuecat_google_key": config.REVENUECAT_GOOGLE_KEY,
                "revenuecat_entitlement": config.REVENUECAT_ENTITLEMENT,
                "iap_enabled": config.revenuecat_ready(),
                # Seasonal layer flags (snow / card / animations / enabled).
                "winter_arc": config.winter_arc_public(),
                # NOTE: the retired Starter and quarterly plans are intentionally NOT
                # advertised to the client. Standard pricing is $19.99/mo and $99/yr
                # (plus the Lucky Wheel promo first-period discounts: $12 first month,
                # $49.99 first year). Existing legacy subscribers keep access via their
                # own plan flag (/api/me), independent of these fields.
                # Diagnostic: is Pillow importable in the RUNNING backend? AI Coach
                # photo analysis needs it; if false, requirements.txt was not
                # installed (e.g. an empty Render buildCommand). Safe to expose
                # (a plain boolean, no secrets).
                "coach_image_ready": bool(getattr(coach, "_PIL", False)),
            })
        if path == "/api/winterarc":
            # Premium-gated automatically (not in _PUBLIC_PATHS). Returns the
            # static content + THIS user's progress. Never trusts the client.
            u = self._require_user()
            if u:
                self._send(200, {
                    "flags": config.winter_arc_public(),
                    "content": winterarc.content(),
                    "state": winterarc.get_state(u["id"]),
                })
            return
        if path == "/api/winterarc/unsubscribe":
            # One-click opt-out of product announcements (public, token-based).
            qs = parse_qs(urlparse(self.path).query)
            ok = winterarc_email.unsubscribe((qs.get("t") or [""])[0])
            return self._send_html(200, winterarc_email.unsubscribe_page(ok))
        if path == "/api/recovery/unsubscribe":
            # One-click marketing opt-out for recovery emails (public, token-based).
            qs = parse_qs(urlparse(self.path).query)
            ok = recovery.unsubscribe((qs.get("t") or [""])[0])
            return self._send_html(200, recovery.unsubscribe_page(ok))
        if path == "/api/me":
            u = self._require_user()
            if u:
                # Self-heal: an account that looks non-premium but holds a Stripe
                # subscription may just have a stale/missed-webhook status. Confirm
                # against Stripe (source of truth) so a paying customer is never
                # locked out of what they bought. Only ever grants (never revokes),
                # and skips the Stripe call for free / definitively-canceled rows.
                if not auth.is_premium(u):
                    try:
                        if billing.reconcile_entitlement(u):
                            u = auth._get_user(u["id"])  # refresh after repair
                    except Exception as e:  # /api/me must never 500
                        print(f"[caloria] entitlement reconcile error: {e}")
                self._send(200, {"user": auth.public_user(u)})
            return
        if path == "/api/meals":
            return self._list_meals()
        if path == "/api/journey":
            u = self._require_user()
            if u:
                self._send(200, journey.compute(u["id"]))
            return
        if path == "/api/craving":
            u = self._require_user()
            if u:
                qs = parse_qs(urlparse(self.path).query)
                food = (qs.get("food") or [""])[0]
                self._send(200, insights.craving_insight(u["id"], food))
            return
        if path == "/api/ritual":
            u = self._require_user()
            if u:
                self._send(200, ritual.state(u["id"]))
            return
        if path == "/api/workout/active":
            self._workout_active()
            return
        if path == "/api/workout/history":
            self._workout_history()
            return
        if path == "/api/notifications":
            u = self._require_user()
            if u:
                items, has_new, _keys = notifications.generate(u["id"])
                if not items:
                    items = [notifications.future_you_empty()]
                self._send(200, {"notifications": items, "has_new": has_new})
            return
        if path == "/api/billing/status":
            u = self._require_user()
            if u:
                self._send(200, billing.subscription_info(u))
            return
        if path == "/api/coach/history":
            u = self._require_user()
            if u:
                self._send(200, {"messages": coach.history(u["id"]) if auth.is_premium(u) else []})
            return
        # ---- admin: owner-only business monitoring (never exposed to users) ----
        if path == "/api/admin/dashboard":
            if not self._require_admin():
                return
            return self._send(200, usage.dashboard())
        if path == "/api/admin/alerts":
            if not self._require_admin():
                return
            return self._send(200, {"alerts": usage.recent_alerts()})
        if path == "/api/admin/overview":
            if not self._require_admin():
                return
            return self._send(200, admin.business_overview())
        if path == "/api/admin/analytics":
            if not self._require_admin():
                return
            return self._send(200, admin.analytics())
        if path == "/api/admin/wheel":
            if not self._require_admin():
                return
            return self._send(200, wheel.conversion_summary())
        if path == "/api/admin/push":
            if not self._require_admin():
                return
            import pushengine
            return self._send(200, pushengine.stats())
        if path == "/api/admin/ai-usage":
            if not self._require_admin():
                return
            qs = parse_qs(urlparse(self.path).query)
            try:
                limit = min(1000, max(1, int((qs.get("limit") or ["200"])[0])))
            except (TypeError, ValueError):
                limit = 200
            start = (qs.get("start") or [None])[0]
            end = (qs.get("end") or [None])[0]
            kind = (qs.get("kind") or [None])[0]
            return self._send(200, {
                "analytics": aicost.analytics(),
                "recent": aicost.recent(limit, start=start, end=end, kind=kind),
            })
        if path == "/api/admin/subscriptions":
            if not self._require_admin():
                return
            return self._send(200, admin.subscriptions())
        if path == "/api/admin/users":
            if not self._require_admin():
                return
            qs = parse_qs(urlparse(self.path).query)
            return self._send(200, {"users": admin.search_users((qs.get("q") or [""])[0])})
        if path == "/api/admin/user":
            if not self._require_admin():
                return
            qs = parse_qs(urlparse(self.path).query)
            email = (qs.get("email") or [""])[0]
            try:
                return self._send(200, admin.user_detail(email))
            except ValueError as e:
                return self._send(404, {"error": str(e)})
        if path == "/api/admin/entitlement-trace":
            # Support tool: show the EXACT premium-access decision chain + live
            # Stripe status for one account; ?fix=1 also self-heals a stale row.
            if not self._require_admin():
                return
            qs = parse_qs(urlparse(self.path).query)
            email = (qs.get("email") or [""])[0]
            fix = (qs.get("fix") or ["0"])[0] in ("1", "true", "yes")
            try:
                return self._send(200, admin.entitlement_trace(email, fix=fix))
            except ValueError as e:
                return self._send(404, {"error": str(e)})
        if path == "/api/admin/community":
            if not self._require_admin():
                return
            return self._send(200, admin.community_moderation())
        if path == "/api/admin/reports":
            if not self._require_admin():
                return
            qs = parse_qs(urlparse(self.path).query)
            return self._send(200, admin.list_reports(status=(qs.get("status") or [""])[0]))
        if path == "/api/admin/moderation-audit":
            if not self._require_admin():
                return
            return self._send(200, {"audit": admin.moderation_audit()})
        if path == "/api/admin/leads":
            # Leads & conversion analytics: funnel counts + searchable lead records.
            if not self._require_admin():
                return
            qs = parse_qs(urlparse(self.path).query)
            return self._send(200, recovery.admin_leads((qs.get("q") or [""])[0]))
        # ---- Caloria Club (founding members) ----
        if path == "/api/club/stats":
            return self._send(200, club.stats())      # public — powers social proof
        if path == "/api/club/unsubscribe":
            # One-click unsubscribe from email footers — returns a branded page.
            qs = parse_qs(urlparse(self.path).query)
            ok = club.unsubscribe((qs.get("e") or [""])[0], (qs.get("t") or [""])[0])
            page = club.UNSUBSCRIBE_PAGE.replace(
                "%HEADING%", "You’ve been unsubscribed. 🤍" if ok else "This link didn’t work."
            ).replace(
                "%BODY%",
                "You won’t receive founder updates anymore. Your Founding Member place "
                "is still yours — you can come back any time." if ok else
                "Please use the unsubscribe link from the bottom of a Caloria email.",
            )
            return self._send_html(200 if ok else 400, page)
        if path == "/api/club/status":
            qs = parse_qs(urlparse(self.path).query)
            st = club.status_by_code((qs.get("code") or [""])[0])
            if not st:
                return self._send(404, {"error": "We couldn't find that membership."})
            return self._send(200, st)
        if path == "/api/club/admin/overview":
            if not self._require_admin():
                return
            return self._send(200, club.overview())
        if path == "/api/club/admin/members":
            if not self._require_admin():
                return
            qs = parse_qs(urlparse(self.path).query)

            def _int(key, default=0):
                try:
                    return int((qs.get(key) or [default])[0])
                except (TypeError, ValueError):
                    return default
            return self._send(200, {"members": club.members(
                (qs.get("q") or [""])[0],
                _int("limit", 200),
                since_days=_int("since"),
                min_referrals=_int("min_ref"),
                invited_only=(qs.get("invited") or ["0"])[0] == "1",
            )})
        if path == "/api/club/admin/audience-count":
            if not self._require_admin():
                return
            qs = parse_qs(urlparse(self.path).query)
            return self._send(200, club.audience_count((qs.get("audience") or ["all"])[0]))
        if path == "/api/club/admin/campaign-count":
            if not self._require_admin():
                return
            qs = parse_qs(urlparse(self.path).query)
            try:
                return self._send(200, club.campaign_recipients((qs.get("kind") or [""])[0]))
            except club.ClubError as e:
                return self._send(e.code, {"error": e.message})
        if path == "/api/admin/winterupdate/audience":
            # READ-ONLY: eligible recipient count + exclusion breakdown for the
            # Winter Update campaign. Queries `users` only; sends nothing.
            if not self._require_admin():
                return
            try:
                return self._send(200, winter_update_email.audience_breakdown())
            except Exception as e:  # noqa: BLE001 — surface cleanly, never 500 raw
                return self._send(503, {"error": f"audience read failed: {e}"})
        if path == "/api/club/admin/health":
            # Launch-control status card: API (reaching this = up), database
            # (live read+write probe), email service (config + today's volume).
            if not self._require_admin():
                return
            db_ok, members = True, 0
            try:
                with db.cursor() as c:
                    members = c.execute("SELECT COUNT(*) AS n FROM club_members").fetchone()["n"]
                db.kv_set("club_health_probe", "ok")   # proves the disk is writable
            except Exception as e:  # noqa: BLE001
                db_ok = False
                print(f"[caloria][club] health probe failed: {e}")
            return self._send(200, {
                "api": True,
                "db": db_ok,
                "db_path": config.DB_PATH,
                "members": members,
                "email_configured": config.email_ready(),
                "emails_sent_today": club.emails_sent_today(),
            })
        if path == "/api/club/admin/leaderboard":
            if not self._require_admin():
                return
            return self._send(200, {"leaderboard": club.leaderboard()})
        if path == "/api/club/admin/updates":
            if not self._require_admin():
                return
            return self._send(200, {"updates": club.updates()})
        # ---- community (Supermodel Wellness Club) ----
        if path == "/api/community/stats":
            return self._send(200, community.stats())  # public — powers social proof
        if path == "/api/community/feed":
            u = self._require_user()
            if not u:
                return
            community.ensure_profile(u)
            qs = parse_qs(urlparse(self.path).query)
            ptype = (qs.get("type") or [None])[0]
            author = (qs.get("author") or [None])[0]
            return self._send(200, {"posts": community.feed(u["id"], ptype=ptype, author_id=int(author) if author else None)})
        if path == "/api/community/wall":
            u = self._require_user()
            if not u:
                return
            community.ensure_profile(u)
            return self._send(200, {"posts": community.wall(u["id"])})
        if path == "/api/community/profile":
            u = self._require_user()
            if not u:
                return
            community.ensure_profile(u)
            qs = parse_qs(urlparse(self.path).query)
            try:
                target = int((qs.get("user_id") or [str(u["id"])])[0])
            except (TypeError, ValueError):
                return self._send(400, {"error": "invalid user_id"})
            try:
                prof = community.get_profile(target, u["id"])
            except community.CommunityError as e:
                return self._send(e.code, {"error": e.message})
            if prof is None:
                return self._send(404, {"error": "This member's profile isn't available."})
            return self._send(200, {"profile": prof, "posts": community.feed(u["id"], author_id=target)})
        if path == "/api/community/comments":
            u = self._require_user()
            if not u:
                return
            qs = parse_qs(urlparse(self.path).query)
            pid = (qs.get("post_id") or [None])[0]
            return self._send(200, {"comments": community.comments(int(pid), viewer_id=u["id"]) if pid else []})
        if path == "/api/community/blocked":
            u = self._require_user()
            if not u:
                return
            return self._send(200, {"blocked": community.blocked_list(u["id"])})
        return self._send(404, {"error": "not found"})

    def do_DELETE(self):
        path = urlparse(self.path).path
        if not self._subscription_gate(path):
            return
        if path == "/api/meals":
            return self._delete_meal()
        if path == "/api/me":
            return self._delete_account()
        if path == "/api/admin/community/post":
            return self._admin_delete_post()
        if path == "/api/admin/community/comment":
            return self._admin_delete_comment()
        return self._send(404, {"error": "not found"})

    def _admin_delete_post(self):
        if not self._require_admin():
            return
        qs = parse_qs(urlparse(self.path).query)
        try:
            pid = int((qs.get("post_id") or [0])[0])
        except (TypeError, ValueError):
            return self._send(400, {"error": "post_id required"})
        self._send(200, community.delete_post(pid))

    def _admin_delete_comment(self):
        if not self._require_admin():
            return
        qs = parse_qs(urlparse(self.path).query)
        try:
            cid = int((qs.get("comment_id") or [0])[0])
        except (TypeError, ValueError):
            return self._send(400, {"error": "comment_id required"})
        self._send(200, community.delete_comment(cid))

    def _delete_account(self):
        u = self._require_user()
        if not u:
            return
        try:
            account.delete_account(u["id"])
        except Exception as e:  # noqa: BLE001
            print(f"[caloria] account deletion failed for user {u['id']}: {e}")
            return self._send(500, {"error": "We couldn't delete your account. Please try again or contact support."})
        self._send(200, {"ok": True, "deleted": True})

    def do_POST(self):
        path = urlparse(self.path).path
        # Webhook needs the raw body for signature verification.
        if path == "/api/billing/webhook":
            return self._webhook()
        # RevenueCat (Apple/Google IAP) webhook — verified by a shared secret in
        # the Authorization header rather than a body signature.
        if path == "/api/revenuecat/webhook":
            return self._rc_webhook()
        # RFC 8058 one-click unsubscribe: mail clients POST (form-encoded, not
        # JSON) to the same signed URL from the List-Unsubscribe header.
        if path == "/api/club/unsubscribe":
            self._raw_body()  # drain the request body
            qs = parse_qs(urlparse(self.path).query)
            ok = club.unsubscribe((qs.get("e") or [""])[0], (qs.get("t") or [""])[0])
            return self._send(200 if ok else 400, {"ok": ok})
        try:
            data = self._json_body()
        except (json.JSONDecodeError, ValueError):
            return self._send(400, {"error": "invalid JSON body"})

        routes = {
            "/api/auth/signup": self._signup,
            "/api/auth/login": self._login,
            "/api/auth/logout": self._logout,
            "/api/auth/verify-code": self._verify_code,
            "/api/auth/resend": self._resend_verification,
            "/api/auth/forgot": self._forgot_password,
            "/api/auth/reset": self._reset_password,
            "/api/auth/reset-check": self._reset_check_code,
            "/api/onboarding": self._onboarding,
            "/api/onboarding/preview": self._onboarding_preview,
            "/api/lead": self._lead_save,
            "/api/lead/resume": self._lead_resume,
            "/api/wheel/spin": self._wheel_spin,
            "/api/wheel/event": self._wheel_event,
            "/api/wheel/status": self._wheel_status,
            "/api/app/paywall-dismissed": self._paywall_dismissed,
            "/api/appstore/notifications": self._appstore_notifications,
            "/api/app/verify/start": self._app_verify_start,
            "/api/app/verify/check": self._app_verify_check,
            "/api/app/register": self._app_register,
            "/api/app/login": self._app_login,
            "/api/app/iap/grant": self._app_iap_grant,
            "/api/app/push/register": self._app_push_register,
            "/api/app/push/unregister": self._app_push_unregister,
            "/api/app/push/prefs": self._app_push_prefs,
            "/api/app/push/test": self._app_push_test,
            "/api/app/push/opened": self._app_push_opened,
            "/api/app/push/debug": self._app_push_debug,
            "/api/app/active": self._app_active,
            "/api/analyze": self._analyze,
            "/api/correct": self._correct,
            "/api/meals": self._save_meal,
            "/api/mealplan": self._mealplan,
            "/api/mealplan/meal": self._mealplan_meal,
            "/api/mealimage": self._mealimage,
            "/api/workout": self._workout,
            "/api/coach": self._coach,
            "/api/community/post": self._community_post,
            "/api/community/like": self._community_like,
            "/api/community/comment": self._community_comment,
            "/api/community/follow": self._community_follow,
            "/api/community/profile": self._community_save_profile,
            "/api/community/report": self._community_report,
            "/api/community/block": self._community_block,
            "/api/community/unblock": self._community_unblock,
            "/api/admin/report/action": self._admin_report_action,
            "/api/ritual/checkin": self._ritual_checkin,
            "/api/ritual/reflect": self._ritual_reflect,
            "/api/ritual/freeze": self._ritual_freeze,
            "/api/notifications/seen": self._notifications_seen,
            "/api/workout/complete": self._workout_complete,
            "/api/auth/change-email": self._change_email,
            "/api/billing/checkout": self._checkout,
            "/api/billing/confirm": self._billing_confirm,
            "/api/billing/portal": self._billing_portal,
            "/api/iap/sync": self._iap_sync,
            "/api/club/join": self._club_join,
            "/api/club/answers": self._club_answers,
            "/api/club/admin/send-update": self._club_send_update,
            "/api/club/admin/send-campaign": self._club_send_campaign,
            "/api/club/admin/test-campaign": self._club_test_campaign,
            "/api/club/admin/preview-campaign": self._club_preview_campaign,
            "/api/club/admin/test-update": self._club_test_update,
            "/api/club/admin/preview-update": self._club_preview_update,
            "/api/club/admin/resume-update": self._club_resume_update,
            "/api/club/admin/resend-welcomes": self._club_resend_welcomes,
            "/api/admin/override": self._admin_override,
            "/api/admin/user/action": self._admin_user_action,
            "/api/admin/email-test": self._admin_email_test,
            # Winter Arc (premium-gated by the dispatcher; admin launch gated inside).
            "/api/winterarc/start": self._winterarc_start,
            "/api/winterarc/complete": self._winterarc_complete,
            "/api/admin/winterarc/launch": self._winterarc_launch,
            # Winter Update broadcast — admin-only; disabled by default
            # (WINTER_UPDATE_ENABLED) and test_mode-safe inside the module.
            "/api/admin/winterupdate/test": self._winterupdate_test,
            "/api/admin/winterupdate/launch": self._winterupdate_launch,
        }
        handler = routes.get(path)
        if handler:
            if not self._subscription_gate(path):
                return
            return handler(data)
        return self._send(404, {"error": "not found"})

    # ---- auth ----
    def _signup(self, data):
        ip = self._client_ip()
        if self._rate_limited("signup", ip) or self._email_ip_limited(ip):
            return
        if not turnstile.verify(data.get("captcha_token", ""), ip):
            return self._send(400, {"error": "Bot check failed. Please try again."})
        try:
            res = auth.signup(data.get("email"), data.get("password"), data.get("name", ""))
        except auth.AuthError as e:
            return self._send(e.code, {"error": e.message})
        try:  # additive: a lead that becomes an account stops the marketing email
            recovery.on_user_registered(res["user"]["email"], res["user"]["id"])
        except Exception as e:  # noqa: BLE001 — must never break signup
            print(f"[caloria][recovery] on_user_registered failed: {e}")
        self._send(200, res)

    def _login(self, data):
        ip = self._client_ip()
        email = str(data.get("email", "")).strip().lower()
        # Per-IP and per-account limits blunt brute-force / credential stuffing.
        if self._rate_limited("login", ip) or (email and self._rate_limited("login_email", email)):
            return
        if not turnstile.verify(data.get("captcha_token", ""), ip):
            return self._send(400, {"error": "Bot check failed. Please try again."})
        try:
            self._send(200, auth.login(data.get("email"), data.get("password")))
        except auth.AuthError as e:
            self._send(e.code, {"error": e.message})

    def _logout(self, data):
        h = self.headers.get("Authorization", "")
        if h.lower().startswith("bearer "):
            auth.logout(h[7:].strip())
        self._send(200, {"ok": True})

    # ---- email verification (6-digit code) & password reset ----
    def _verify_code(self, data):
        # Brute-force guard (per IP) on top of the per-code attempt cap.
        if self._rate_limited("verify_code", self._client_ip()):
            return
        email = str(data.get("email", ""))
        code = str(data.get("code", ""))
        if not auth.verify_email_code(email, code):
            return self._send(400, {
                "error": "That code is incorrect or has expired. "
                         "Please check the code or request a new one.",
            })
        try:  # additive: verified → Email C (incomplete registration) no longer applies
            recovery.on_email_verified(email)
        except Exception as e:  # noqa: BLE001 — must never break verification
            print(f"[caloria][recovery] on_email_verified failed: {e}")
        self._send(200, {"ok": True, "verified": True})

    def _resend_verification(self, data):
        ip = self._client_ip()
        if self._rate_limited("resend", ip) or self._email_ip_limited(ip):
            return
        if self._email_captcha_failed(data, ip):
            return
        # Prefer the signed-in user; fall back to a supplied email. Always neutral.
        u = self._user()
        email = u["email"] if u else str(data.get("email", ""))
        # Per-recipient cooldown + hourly cap (shared "verify" budget).
        if self._email_throttled("verify", email):
            return
        auth.resend_verification(email)
        self._send(200, {"ok": True})

    def _change_email(self, data):
        """Let a signed-in (typically UNVERIFIED) user correct the email they
        signed up with, then re-send a fresh code to the new address. Requires the
        account's own session token, so it can only change your own email."""
        ip = self._client_ip()
        if self._rate_limited("change_email", ip) or self._email_ip_limited(ip):
            return
        u = self._require_user()
        if not u:
            return
        if self._email_captcha_failed(data, ip):
            return
        # Per-recipient cooldown + hourly cap (shared "verify" budget) so the new
        # address can't be used to fire off a burst of verification emails.
        if self._email_throttled("verify", str(data.get("email", ""))):
            return
        try:
            new_email = auth.change_email(u["id"], data.get("email", ""))
        except auth.AuthError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, {"ok": True, "email": new_email,
                         "user": auth.public_user(self._user())})

    def _forgot_password(self, data):
        ip = self._client_ip()
        if self._rate_limited("forgot", ip) or self._email_ip_limited(ip):
            return
        if self._email_captcha_failed(data, ip):
            return
        email = str(data.get("email", ""))
        # Per-recipient cooldown + hourly cap. Keyed on the submitted address only
        # (frequency-based), so a 429 here still reveals nothing about existence.
        if self._email_throttled("reset", email):
            return
        auth.request_reset(email)
        # Always 200 — never reveal whether the email exists (no enumeration).
        self._send(200, {"ok": True})

    def _reset_password(self, data):
        # Code-based reset: {email, code, password}. Rate-limited like verify.
        if self._rate_limited("verify_code", self._client_ip()):
            return
        try:
            ok = auth.reset_password_with_code(
                str(data.get("email", "")), str(data.get("code", "")),
                str(data.get("password", "")),
            )
        except auth.AuthError as e:
            return self._send(e.code, {"error": e.message})
        if not ok:
            return self._send(400, {
                "error": "That code is incorrect or has expired. Please check the code or request a new one.",
                "expired": True,
            })
        # `ok` is an auth payload {token, user}: log the user straight in so they
        # never have to re-type the new password (avoids password-manager autofill
        # submitting the OLD saved password). Still backward compatible: `ok` is
        # truthy and also carries `token`.
        self._send(200, ok)

    def _reset_check_code(self, data):
        """Non-burning check so the UI can advance to the new-password step."""
        if self._rate_limited("verify_code", self._client_ip()):
            return
        ok = auth.check_reset_code(str(data.get("email", "")), str(data.get("code", "")))
        if not ok:
            return self._send(400, {"error": "That code is incorrect or has expired."})
        self._send(200, {"ok": True})

    def _notifications_seen(self, data):
        u = self._require_user()
        if not u:
            return
        keys = data.get("keys") or []
        if isinstance(keys, list):
            notifications.mark_seen(u["id"], [str(k) for k in keys if k])
        self._send(200, {"ok": True})

    def _workout_complete(self, data):
        u = self._require_user()
        if not u:
            return
        if not self._require_premium(u):   # workouts are a paid feature
            return
        self._send(200, workout.complete(u["id"]))

    # ---- daily ritual ----
    def _ritual_checkin(self, data):
        u = self._require_user()
        if not u:
            return
        try:
            res = ritual.save_checkin(u["id"], data.get("energy"), data.get("mood"),
                                      data.get("sleep"), data.get("hydration"))
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        self._send(200, res)

    def _ritual_reflect(self, data):
        u = self._require_user()
        if not u:
            return
        try:
            res = ritual.save_reflection(u["id"], data.get("reflection"))
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        self._send(200, res)

    def _ritual_freeze(self, data):
        u = self._require_user()
        if not u:
            return
        try:
            res = ritual.use_freeze(u["id"])
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        self._send(200, res)

    def _onboarding(self, data):
        u = self._require_user()
        if not u:
            return
        profile = data.get("profile") or data
        self._send(200, auth.save_profile(u["id"], profile))

    def _onboarding_preview(self, data):
        """PUBLIC — compute targets from the questionnaire answers WITHOUT an
        account or saving anything, so the results screen can be shown before
        sign-up (new onboarding order). Uses the exact same nutrition_engine math
        as /api/onboarding; the answers are saved later, once the account exists."""
        profile = data.get("profile") or data
        try:
            targets = auth.compute_targets(profile)
        except Exception as e:  # noqa: BLE001 — never 500 the funnel
            print(f"[caloria] onboarding preview failed: {e}")
            return self._send(400, {"error": "We couldn't build your plan. Please try again."})
        self._send(200, {"targets": targets})

    def _lead_save(self, data):
        """PUBLIC — persist a prospect's email + 7-step assessment as a *lead*
        BEFORE any account/payment, so results survive a refresh and the Stripe
        customer can later be matched back. No account, no session, no email sent;
        the email is NOT treated as verified. Returns an unguessable lead id the
        client keeps to resume. Rate-limited per IP."""
        ip = self._client_ip()
        if self._rate_limited("lead", ip):
            return
        if self._email_captcha_failed(data, ip):   # no-op unless TURNSTILE_PROTECT_EMAIL
            return
        try:
            res = leads.create_or_update(
                data.get("lead_id"), data.get("email"), data.get("profile") or {},
                # EXPLICIT marketing opt-in only — entering an email never on its
                # own grants consent for the re-engagement email (Email A).
                marketing_consent=bool(data.get("marketing_consent")),
                source=str(data.get("source") or "popup")[:40])
        except leads.LeadError as e:
            return self._send(400, {"error": str(e)})
        self._send(200, {"ok": True, "lead_id": res["id"], "email": res["email"]})

    def _lead_resume(self, data):
        """PUBLIC — return a lead's saved email + assessment by its secret id, so a
        returning/refreshing prospect keeps her results. 404 if unknown."""
        lead = leads.get(data.get("lead_id"))
        if not lead:
            return self._send(404, {"error": "not found"})
        self._send(200, {"ok": True, "lead_id": lead["id"], "email": lead["email"],
                         "profile": lead["profile"], "status": lead["status"]})

    # ---- Lucky Wheel (new visitors) ----
    def _wheel_spin(self, data):
        """PUBLIC — spin the Lucky Wheel. The BACKEND picks the prize (weighted,
        secure) and persists a pending redemption BEFORE returning, so the frontend
        animation merely stops on the prize the server already chose. A session that
        already holds an active offer gets the SAME one back (refresh never rerolls).
        The binding new-customer gate runs later at checkout. Rate-limited per IP."""
        ip = self._client_ip()
        if self._rate_limited("wheel_spin", ip):
            return
        if not config.wheel_ready():
            return self._send(403, {"error": "The Lucky Wheel is not available right now."})
        session = data.get("wheel_session")
        if not (isinstance(session, str) and session):
            session = wheel.new_session()
        # Pass identity through only for dedup/binding if a (rare) signed-in visitor
        # spins; we never trust a client-supplied email for a prize.
        u = self._user()
        email = user_id = None
        if u:
            keys = u.keys()
            email = u["email"] if "email" in keys else None
            user_id = u["id"] if "id" in keys else None
            # Authenticated spin → account-bound gating (one spin per account; blocked
            # for subscribers / already-won / already-redeemed, survives reinstall).
            state = wheel.account_wheel_state(u)
            if not state.get("can_spin"):
                if state.get("reason") == "already_won" and state.get("offer"):
                    return self._send(200, {"ok": True, **state["offer"]})
                return self._send(403, {"error": "The Lucky Wheel isn't available for this account.",
                                        "reason": state.get("reason")})
        try:
            offer = wheel.create_redemption(session, email=email, user_id=user_id)
        except wheel.WheelError as e:
            return self._send(400, {"error": str(e)})
        self._send(200, {"ok": True, **offer})

    def _wheel_event(self, data):
        """PUBLIC — append a Lucky Wheel funnel analytics event (popup_shown,
        spin_initiated, winning_shown, join_clicked, ...). Best-effort, rate-limited."""
        ip = self._client_ip()
        if self._rate_limited("wheel_event", ip):
            return
        event = data.get("event")
        if not isinstance(event, str) or not event:
            return self._send(400, {"error": "event required"})
        wheel.log_event(
            event,
            redemption_id=data.get("redemption_id"),
            wheel_session=data.get("wheel_session"),
            prize=data.get("prize"),
            meta=data.get("meta") if isinstance(data.get("meta"), dict) else None,
        )
        self._send(200, {"ok": True})

    def _wheel_status(self, data):
        """AUTHENTICATED — account-bound Lucky Wheel gating (web + iOS). Returns
        whether this user may spin, has already won an unredeemed prize, or is
        blocked. Backend-authoritative so the wheel survives reinstall / another
        device and is never shown to subscribers or already-won/redeemed accounts."""
        u = self._require_user()
        if not u:
            return
        self._send(200, wheel.account_wheel_state(u))

    def _paywall_dismissed(self, data):
        """AUTHENTICATED — record that the user dismissed the STANDARD paywall
        without purchasing. This arms the Lucky Wheel for a later app launch. No-op
        for users who are already subscribed."""
        u = self._require_user()
        if not u:
            return
        try:
            import auth as _auth, datetime as _dt
            if not (_auth.is_premium(u) or (("iap_active" in u.keys()) and u["iap_active"])):
                now_iso = _dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
                with db.cursor() as c:
                    c.execute(
                        "UPDATE users SET paywall_dismissed_at = COALESCE(paywall_dismissed_at, ?) "
                        "WHERE id = ?",
                        (now_iso, u["id"]),
                    )
        except Exception as e:  # noqa: BLE001
            print(f"[caloria] paywall_dismissed failed: {e}")
        self._send(200, {"ok": True, **wheel.account_wheel_state(self._user() or u)})

    # ---- NATIVE iOS onboarding (verify-first) ----
    def _app_gate(self) -> bool:
        if not appauth.app_secret_ok(self.headers.get("X-Caloria-App", "")):
            self._send(403, {"error": "app client not authorized"})
            return False
        return True

    def _app_verify_start(self, data):
        if not self._app_gate():
            return
        if self._rate_limited("app_verify", self._client_ip()):
            return
        # Per-recipient cooldown + hourly cap (shared "verify" budget with the web
        # resend/forgot/change-email paths) so the native app can't bypass the
        # email-abuse protection. Clear 429 + Retry-After when throttled.
        if self._email_throttled("verify", str(data.get("email", ""))):
            return
        try:
            self._send(200, appauth.start_verification(data.get("email"), data.get("name", "")))
        except appauth.AppAuthError as e:
            self._send(e.code, {"error": e.message})

    def _app_verify_check(self, data):
        if not self._app_gate():
            return
        try:
            self._send(200, appauth.check_code(data.get("email"), data.get("code")))
        except appauth.AppAuthError as e:
            self._send(e.code, {"error": e.message})

    def _app_register(self, data):
        if not self._app_gate():
            return
        try:
            self._send(200, appauth.register(
                data.get("email"), data.get("password"), data.get("name", ""), data.get("profile")))
        except appauth.AppAuthError as e:
            self._send(e.code, {"error": e.message})

    def _app_login(self, data):
        # NATIVE iOS login. Additive + isolated: the website login /api/auth/login
        # and its Cloudflare Turnstile are untouched. The native client is gated by
        # the X-Caloria-App secret (app_secret_ok) INSTEAD of the browser Turnstile
        # widget, with the SAME per-IP + per-account rate limits as the web login.
        # Accounts, password hashing, ban/deactivation gates and session tokens are
        # the shared auth.login. Nothing is duplicated and no website code changes.
        if not self._app_gate():
            return
        ip = self._client_ip()
        email = str(data.get("email", "")).strip().lower()
        if self._rate_limited("login", ip) or (email and self._rate_limited("login_email", email)):
            return
        try:
            self._send(200, auth.login(data.get("email"), data.get("password")))
        except auth.AuthError as e:
            self._send(e.code, {"error": e.message})

    def _app_iap_grant(self, data):
        if not self._app_gate():
            return
        u = self._require_user()
        if not u:
            return
        # SECURE: the app sends Apple's signed transaction (StoreKit 2 JWS). We verify
        # its signature + certificate chain (anchored to Apple Root CA G3) and claims
        # BEFORE granting anything. An unverifiable transaction grants nothing.
        signed = data.get("signed_transaction") or data.get("jws") or data.get("signedTransaction")
        if not isinstance(signed, str) or not signed:
            return self._send(400, {"error": "Missing signed transaction."})
        try:
            allowed = set(config.IOS_PRODUCTS.values())
            payload = appstore.verify_signed_transaction(signed, allowed_products=allowed)
        except appstore.AppStoreError as e:
            print(f"[caloria][iap] verification FAILED for user {u['id']}: {e}")
            return self._send(400, {"error": "Could not verify the App Store purchase."})
        product = payload.get("productId")
        res = appauth.grant_premium(u, product_id=product, expires_ms=payload.get("expiresDate"),
                                    original_tx=payload.get("originalTransactionId"))
        # If this is a Lucky-Wheel product, mark the account's pending wheel prize
        # redeemed (idempotent) so the wheel never reappears / can't be re-won.
        try:
            wheel.mark_redeemed_by_product(auth._get_user(u["id"]), product)
        except Exception as e:  # noqa: BLE001
            print(f"[caloria][iap] wheel redeem bookkeeping failed: {e}")
        self._send(200, res)

    def _app_push_register(self, data):
        """Register/refresh an APNs device token (app-gated). Works pre-login (token is
        bound to the user when one is signed in, else stored unbound). Idempotent."""
        if not self._app_gate():
            return
        token = str(data.get("token", "")).strip()
        env = str(data.get("environment", "sandbox")).strip().lower()
        u = self._user()   # optional — no 401 if signed out
        ok = push.register_token(token, (u["id"] if u else None), environment=env)
        if not ok:
            return self._send(400, {"error": "Invalid device token."})
        # Capture the device's IANA timezone for local-time scheduling (best-effort;
        # an unknown tz is ignored). Only meaningful once a user is signed in.
        tz = data.get("timezone")
        if u:
            db.touch_last_seen(u["id"])   # launch/registration counts as real activity
            if tz:
                try:
                    pushprefs.set_timezone(u["id"], tz)
                except Exception as e:  # noqa: BLE001 — never fail registration over tz
                    print(f"[caloria][push] tz capture skipped: {e}")
        self._send(200, {"ok": True})

    def _app_push_prefs(self, data):
        """Read or update the signed-in user's push preferences (app-gated, user-required).
        Body may contain any of: master, the six category toggles, quiet_start,
        quiet_end, timezone. Always returns the full current preferences."""
        if not self._app_gate():
            return
        u = self._user()
        if not u:
            return self._send(401, {"error": "login required"})
        # Tone is now chosen AUTOMATICALLY by the rotation engine — it is intentionally
        # NOT a user-settable preference, so "tone" is not accepted here.
        changes = {k: v for k, v in (data or {}).items()
                   if k in ("master", *pushprefs.CATEGORIES, "quiet_start", "quiet_end",
                            "timezone")}
        prefs = pushprefs.set_prefs(u["id"], changes) if changes else pushprefs.get(u["id"])
        self._send(200, {"ok": True, "prefs": prefs, "categories": list(pushprefs.CATEGORIES)})

    def _app_push_test(self, data):
        """Send ONE sample notification to the CALLER'S OWN devices for on-device
        verification (app-gated, user-required). Cannot reach any other user."""
        if not self._app_gate():
            return
        u = self._user()
        if not u:
            return self._send(401, {"error": "login required"})
        import pushengine
        result = pushengine.send_test(u["id"], str((data or {}).get("category", "") or "") or None)
        self._send(200, {"ok": True, **result})

    def _app_push_opened(self, data):
        """Record that the signed-in user TAPPED a notification (open tracking +
        adaptive frequency). Body: {d: <dedup_key>}. App-gated, user-required."""
        if not self._app_gate():
            return
        u = self._user()
        if not u:
            return self._send(401, {"error": "login required"})
        import pushengine
        marked = pushengine.mark_opened(u["id"], str((data or {}).get("d", "")).strip())
        self._send(200, {"ok": True, "recorded": marked})

    def _app_active(self, data):
        """Heartbeat: the app opened / came to the foreground. Records REAL app
        activity (users.last_seen_at) so the push inactivity engine resets the
        24h/3d/7d/14d sequence the moment the user returns — independent of whether
        they log anything. App-gated, user-required, best-effort (never 500s)."""
        if not self._app_gate():
            return
        u = self._user()
        if not u:
            return self._send(401, {"error": "login required"})
        db.touch_last_seen(u["id"])
        # Capture the device timezone opportunistically (same as registration).
        tz = (data or {}).get("timezone")
        if tz:
            try:
                pushprefs.set_timezone(u["id"], tz)
            except Exception as e:  # noqa: BLE001
                print(f"[caloria][push] tz capture skipped: {e}")
        self._send(200, {"ok": True})

    def _app_push_debug(self, data):
        """DEV-ONLY test harness for the retention engine (app-gated, user-required).
        Restricted to an ADMIN or a user in PUSH_TEST_USER_IDS, and acts ONLY on the
        caller's own device tokens — so it can never reach a real user and does NOT
        depend on PUSH_CAMPAIGNS_ENABLED (that stays off in production). Actions:
          • {action:"list"}                              → all fireable trigger keys
          • {action:"fire", trigger, days?, respect_quiet?} → fire ONE trigger now
          • {action:"simulate", days, respect_quiet?}    → run the decision engine for
            N days inactive (days<=0 = active-again, proves the sequence stops)
          • {action:"reset"}                              → clear caller's push_history
        None of these mutate meals / users / subscription data."""
        if not self._app_gate():
            return
        u = self._user()
        if not u:
            return self._send(401, {"error": "login required"})
        if not (self._is_admin(u) or int(u["id"]) in config.PUSH_TEST_USER_IDS):
            return self._send(403, {"error": "debug push is limited to admin / test accounts"})
        import pushengine
        action = str((data or {}).get("action", "")).strip().lower()
        respect_quiet = bool((data or {}).get("respect_quiet", False))
        tone = str((data or {}).get("tone", "")).strip().lower() or None
        if action == "list":
            return self._send(200, {"ok": True, "triggers": pushengine.debug_scenarios(),
                                    "copy_keys": pushengine.debug_copy_keys(),
                                    "tones": list(pushprefs.VALID_TONES)})
        if action == "reset":
            return self._send(200, {"ok": True, **pushengine.debug_reset(u["id"])})
        if action == "fire":
            # `copy` fires an exact message by copy key; `trigger` runs the real
            # trigger->copy->link mapping. One of the two is provided. Optional `tone`
            # previews a specific personality (sweet|sassy|roast).
            copy_key = str((data or {}).get("copy", "")).strip()
            if copy_key:
                return self._send(200, {"ok": True, **pushengine.debug_fire_copy(u["id"], copy_key, tone=tone)})
            trig = str((data or {}).get("trigger", "")).strip()
            days = (data or {}).get("days")
            return self._send(200, {"ok": True,
                                    **pushengine.debug_fire(u["id"], trig, days=days,
                                                            respect_quiet=respect_quiet)})
        if action == "simulate":
            try:
                days = int((data or {}).get("days", 0))
            except (TypeError, ValueError):
                return self._send(400, {"error": "days must be an integer"})
            return self._send(200, {"ok": True,
                                    **pushengine.debug_simulate(u["id"], days,
                                                                respect_quiet=respect_quiet)})
        if action == "report":
            # READ-ONLY: per-category eligible/skipped + reason for THIS user, right now.
            return self._send(200, {"ok": True, **pushengine.evaluate_explain(u["id"])})
        return self._send(400, {"error": "unknown action",
                                "actions": ["list", "fire", "simulate", "reset", "report"]})

    def _app_push_unregister(self, data):
        """Remove ONE device's APNs token on logout (app-gated). Deletes only the given
        token, never other tokens of the user. Idempotent — always 200 so logout never
        blocks on it (the client calls this best-effort)."""
        if not self._app_gate():
            return
        token = str(data.get("token", "")).strip()
        if token:
            push.delete_token(token)
        self._send(200, {"ok": True})

    def _appstore_notifications(self, data):
        """App Store Server Notifications V2 (PUBLIC). Apple POSTs {signedPayload};
        we VERIFY the JWS (signature + chain pinned to Apple Root CA G3) and its nested
        signed transaction, then apply the change (renew / cancel / refund / expire /
        billing issue) to the matching account. Always answers 200 on a verified
        payload so Apple does not retry; a bad signature is rejected."""
        signed = (data or {}).get("signedPayload")
        if not isinstance(signed, str) or not signed:
            return self._send(400, {"error": "missing signedPayload"})
        try:
            decoded = appstore.verify_notification(signed)
        except appstore.AppStoreError as e:
            print(f"[caloria][assn] notification verification FAILED: {e}")
            return self._send(400, {"error": "invalid notification signature"})
        try:
            status = appstore.handle_notification(decoded)
            print(f"[caloria][assn] {status}")
        except Exception as e:  # noqa: BLE001
            print(f"[caloria][assn] handler error: {e}")
        self._send(200, {"ok": True})

    # ---- scanning (gated) ----
    def _analyze(self, data):
        u = self._require_user()
        if not u:
            return
        if not self._require_verified(u):
            return
        if not self._require_premium(u):   # no free scans — paid subscription required
            return
        if not self._require_ai(u):        # AI Meal Scan is Premium-only (not Starter)
            return
        admin = self._is_admin(u)
        # Premium monthly safeguard — internal only. Neutral message, no mention of
        # limits/quotas, no upgrade prompt (they already pay).
        if not usage.allowed(u["id"], "scans", is_admin=admin):
            return self._send(503, {
                "error": "We’re processing a high volume of requests right now. "
                         "Please try again in a little while."
            })
        image = data.get("image", "")
        if not imagevalid.is_valid_image_data_url(image):
            return self._send(400, {"error": "expected { image: <data URL> }"})
        if not config.openai_ready():
            # AI vision not configured — fail cleanly and never leak provider details.
            return self._send(503, {
                "error": "AI meal scanning is temporarily unavailable. Please try again soon."
            })
        try:
            result = pipeline.analyze_meal(image, user_id=u["id"])
        except vision.VisionError as e:
            print(f"[caloria] vision error for user {u['id']}: {e}")  # detail stays server-side
            return self._send(503, {
                "error": "We couldn't analyse that photo right now. Please try again."
            })
        except Exception as e:  # noqa: BLE001
            # Log full detail server-side; return a generic message (no internals).
            print(f"[caloria] analyze failed for user {u['id']}: {e}")
            return self._send(500, {"error": "Something went wrong analysing that photo. Please try again."})

        with db.cursor() as c:
            c.execute("UPDATE users SET scans_used = scans_used + 1 WHERE id = ?", (u["id"],))
        # Meter only on success (failed AI calls cost nothing → don't count them).
        usage.record(u["id"], "scans", email=u["email"], plan=u["plan"], is_admin=admin)
        result["scans_used"] = u["scans_used"] + 1
        # Winter Arc: a SUCCESSFUL meal scan auto-completes a 'scan' task (if the
        # arc is started and such a task is currently available). Idempotent;
        # never affects the scan on failure.
        try:
            w = winterarc.auto_complete(u["id"], "scan")
            if w:
                result["winter"] = w
        except Exception as e:  # noqa: BLE001
            print(f"[caloria] winter auto-complete (scan) failed: {e}")
        self._send(200, result)

    def _correct(self, data):
        if not self._require_user():
            return
        saved = learning.record_corrections(data.get("corrections", []))
        self._send(200, {"ok": True, "saved": saved})

    # ---- history ----
    def _list_meals(self):
        u = self._require_user()
        if not u:
            return
        with db.cursor() as c:
            rows = c.execute(
                "SELECT id, name, image, data_json, created_at FROM meals "
                "WHERE user_id = ? ORDER BY id DESC LIMIT 200",
                (u["id"],),
            ).fetchall()
        meals = [{
            "id": r["id"], "name": r["name"], "image": r["image"],
            "created_at": r["created_at"], **json.loads(r["data_json"]),
        } for r in rows]
        self._send(200, {"meals": meals})

    def _save_meal(self, data):
        u = self._require_user()
        if not u:
            return
        meal = data.get("meal") or {}
        payload = {k: meal.get(k) for k in
                   ("calories", "protein", "carbs", "fats", "fiber", "sugar", "sodium")}
        with db.cursor() as c:
            c.execute(
                "INSERT INTO meals (user_id, name, image, data_json) VALUES (?,?,?,?)",
                (u["id"], str(meal.get("name", "Meal"))[:120], meal.get("image"), json.dumps(payload)),
            )
            meal_id = c.lastrowid
        try:
            winterarc.auto_complete(u["id"], "scan")   # logging a meal counts too
        except Exception as e:  # noqa: BLE001
            print(f"[caloria] winter auto-complete (meal) failed: {e}")
        self._send(200, {"ok": True, "id": meal_id})

    def _delete_meal(self):
        u = self._require_user()
        if not u:
            return
        qs = parse_qs(urlparse(self.path).query)
        mid = (qs.get("id") or [None])[0]
        if not mid:
            return self._send(400, {"error": "missing id"})
        with db.cursor() as c:
            c.execute("DELETE FROM meals WHERE id = ? AND user_id = ?", (int(mid), u["id"]))
        self._send(200, {"ok": True})

    # ---- meal planner ----
    def _mealplan(self, data):
        u = self._require_user()
        if not u:
            return
        if not self._require_premium(u):   # paid-only feature
            return
        if not u["targets_json"]:
            return self._send(400, {"error": "Complete onboarding first.", "needs_onboarding": True})
        targets = json.loads(u["targets_json"])
        modes = data.get("modes") or []
        basic = False
        # Honour allergies / food exclusions captured during onboarding.
        exclusions = list(data.get("exclusions") or [])
        if u["profile_json"]:
            prof = json.loads(u["profile_json"])
            for key in ("allergies", "exclusions"):
                v = prof.get(key)
                if isinstance(v, list):
                    exclusions += v
                elif isinstance(v, str) and v.strip():
                    exclusions += [x for x in v.replace(";", ",").split(",")]
        # Per-user rotating offset so each generation surfaces different meals.
        ck = f"mealcursor:{u['id']}"
        try:
            offset = int(db.kv_get(ck) or 0)
        except (TypeError, ValueError):
            offset = 0
        db.kv_set(ck, str(offset + 1))
        try:
            plan = mealplan.generate_plan(targets, modes, exclusions=exclusions, offset=offset)
        except Exception as e:  # noqa: BLE001
            print(f"[caloria] mealplan failed for user {u['id']}: {e}")
            return self._send(503, {"error": "Couldn't build your meal plan right now. Please try again."})
        plan["basic"] = basic
        self._send(200, plan)

    def _mealplan_meal(self, data):
        u = self._require_user()
        if not u:
            return
        if not auth.is_premium(u):
            return self._send(402, {
                "error": "Swapping & regenerating meals is a Premium feature.",
                "upgrade": True,
            })
        try:
            meal = mealplan.regenerate_meal(
                str(data.get("slot", "Meal")),
                int(data.get("target_calories", 400)),
                data.get("modes") or [],
                str(data.get("avoid", "")),
            )
        except Exception as e:  # noqa: BLE001
            print(f"[caloria] meal regen failed for user {u['id']}: {e}")
            return self._send(503, {"error": "Couldn't regenerate that meal right now. Please try again."})
        self._send(200, {"meal": meal})

    def _mealimage(self, data):
        u = self._require_user()
        if not u:
            return
        if not self._require_premium(u):   # paid-only (can incur image-gen cost)
            return
        try:
            url = images.generate(str(data.get("dish", "")).strip()[:120])
        except images.ImageError as e:
            return self._send(503, {"error": str(e)})
        self._send(200, {"url": url})

    # ---- workout generator ----
    def _workout(self, data):
        u = self._require_user()
        if not u:
            return
        if not self._require_premium(u):   # paid-only feature
            return
        category = (data.get("category") or "full_body").strip()
        goal = (data.get("goal") or "").strip()
        equipment = (data.get("equipment") or "").strip()
        level = (data.get("level") or "").strip()
        try:
            duration = int(data.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0
        # Fall back to the saved onboarding profile, then to sensible defaults.
        base = json.loads(u["profile_json"]) if u["profile_json"] else {}
        goal = goal or base.get("goal") or "fat_loss"
        level = level or base.get("level") or "intermediate"
        equipment = equipment or base.get("equipment") or "gym"
        duration = duration or int(base.get("duration") or 30)
        try:
            plan = workout.generate_one(u["id"], category, goal=goal,
                                        equipment=equipment, duration=duration, level=level)
        except Exception as e:  # noqa: BLE001
            print(f"[caloria] workout gen failed for user {u['id']}: {e}")
            return self._send(503, {"error": "Couldn't build your workout right now. Please try again."})
        self._send(200, {"plan": plan})

    def _workout_active(self):
        u = self._require_user()
        if not u:
            return
        if not self._require_premium(u):
            return
        self._send(200, {"plan": workout.active(u["id"])})

    def _workout_history(self):
        u = self._require_user()
        if not u:
            return
        if not self._require_premium(u):
            return
        self._send(200, {"history": workout.history(u["id"])})

    # ---- AI coach chat (premium) ----
    def _coach(self, data):
        u = self._require_user()
        if not u:
            return
        if not self._require_verified(u):
            return
        if not self._require_ai(u):   # AI Coach is Premium-only (not Starter) — blocks before any AI call
            return
        admin = self._is_admin(u)
        # Premium monthly safeguard — internal only. Neutral message.
        if not usage.allowed(u["id"], "coach", is_admin=admin):
            return self._send(503, {
                "error": "This feature is temporarily unavailable. Please try again shortly."
            })
        profile = json.loads(u["profile_json"]) if u["profile_json"] else None
        image = data.get("image") or None
        if image is not None:
            # Server-side validation (never trust the client): safe raster type +
            # size cap. The optimizer re-checks and strips EXIF before any send.
            if not imagevalid.is_valid_image_data_url(image, max_len=int(config.COACH_IMAGE_MAX_BYTES * 1.4) + 4096):
                return self._send(400, {"error": "Please attach a JPEG, PNG or WebP image under the size limit."})
        try:
            answer = coach.reply(u["id"], data.get("message", ""), profile, image_data_url=image)
        except coach.ImageError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            print(f"[caloria] coach failed for user {u['id']}: {e}")   # detail stays server-side
            return self._send(503, {"error": "The coach is unavailable right now. Please try again."})
        usage.record(u["id"], "coach", email=u["email"], plan=u["plan"], is_admin=admin)
        resp = {"reply": answer}
        try:
            w = winterarc.auto_complete(u["id"], "coach")   # a sent coach message
            if w:
                resp["winter"] = w
        except Exception as e:  # noqa: BLE001
            print(f"[caloria] winter auto-complete (coach) failed: {e}")
        self._send(200, resp)

    # ---- Caloria Club (founding members) ----
    def _club_join(self, data):
        if self._rate_limited("club_join", self._client_ip()):
            return
        try:
            res = club.join(str(data.get("email", "")), str(data.get("ref", "")))
        except club.ClubError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, res)

    def _club_answers(self, data):
        """Save one or more founding-onboarding answers for a member (by code)."""
        if self._rate_limited("club_answers", self._client_ip()):
            return
        try:
            res = club.save_answers(str(data.get("code", "")), data)
        except club.ClubError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, res)

    def _club_send_update(self, data):
        if not self._require_admin():
            return
        try:
            res = club.send_update(str(data.get("subject", "")), str(data.get("message", "")),
                                   str(data.get("audience", "all")))
        except club.ClubError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, res)

    def _club_send_campaign(self, data):
        """Send a pre-built campaign (Tomorrow / Early Access) to all members."""
        if not self._require_admin():
            return
        try:
            res = club.send_campaign(str(data.get("kind", "")))
        except club.ClubError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, res)

    def _club_test_campaign(self, data):
        """Send ONE copy of a pre-built campaign (e.g. Follow-up) to the signed-in
        admin only — never logged as a campaign, so it doesn't affect dedup."""
        u = self._require_admin()
        if not u:
            return
        try:
            res = club.test_campaign(str(data.get("kind", "")), u["email"])
        except club.ClubError as e:
            return self._send(e.code, {"error": e.message})
        except Exception as e:  # noqa: BLE001 — surface provider errors cleanly
            print(f"[caloria][club] campaign test email failed: {e}")
            return self._send(503, {"error": "The test email could not be sent. Please try again."})
        self._send(200, res)

    def _club_preview_campaign(self, data):
        """Render a pre-built campaign exactly as members receive it (for the
        admin preview iframe). Sends nothing."""
        u = self._require_admin()
        if not u:
            return
        try:
            res = club.preview_campaign(str(data.get("kind", "")), u["email"])
        except club.ClubError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, res)

    def _club_test_update(self, data):
        """Send one personalized test email to the signed-in admin only."""
        u = self._require_admin()
        if not u:
            return
        try:
            res = club.send_test(str(data.get("subject", "")), str(data.get("message", "")),
                                 u["email"])
        except club.ClubError as e:
            return self._send(e.code, {"error": e.message})
        except Exception as e:  # noqa: BLE001 — surface provider errors cleanly
            print(f"[caloria][club] test email failed: {e}")
            return self._send(503, {"error": "The test email could not be sent. Please try again."})
        self._send(200, res)

    def _club_preview_update(self, data):
        if not self._require_admin():
            return
        try:
            res = club.preview_update(str(data.get("subject", "")), str(data.get("message", "")))
        except club.ClubError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, res)

    def _club_resend_welcomes(self, data):
        """Re-attempt welcome letters for members who never got one (rate-limit days)."""
        if not self._require_admin():
            return
        try:
            self._send(200, club.resend_welcomes())
        except club.ClubError as e:
            self._send(e.code, {"error": e.message})

    def _club_resume_update(self, data):
        if not self._require_admin():
            return
        try:
            res = club.resume_update(int(data.get("id", 0)))
        except club.ClubError as e:
            return self._send(e.code, {"error": e.message})
        except (TypeError, ValueError):
            return self._send(400, {"error": "invalid campaign id"})
        self._send(200, res)

    # ---- admin overrides (owner-only; no code changes needed at runtime) ----
    def _admin_override(self, data):
        if not self._require_admin():
            return
        action = str(data.get("action", "")).strip()
        email = str(data.get("email", "")).strip().lower()
        try:
            if action == "set_limit":
                res = usage.set_limit(
                    email,
                    scan_limit=data.get("scan_limit"),
                    coach_limit=data.get("coach_limit"),
                )
            elif action == "grant_bonus":
                res = usage.grant_bonus(
                    email,
                    scans=int(data.get("scans", 0) or 0),
                    coach=int(data.get("coach", 0) or 0),
                )
            elif action == "reset_usage":
                res = usage.reset_usage(email)
            elif action == "snapshot":
                res = usage.snapshot(email)
            else:
                return self._send(400, {"error": "unknown action"})
        except ValueError as e:
            return self._send(404, {"error": str(e)})
        self._send(200, {"ok": True, "user": res})

    def _admin_user_action(self, data):
        if not self._require_admin():
            return
        action = str(data.get("action", "")).strip()
        email = str(data.get("email", "")).strip().lower()
        try:
            if action == "activate":
                res = admin.set_active(email, True)
            elif action == "deactivate":
                res = admin.set_active(email, False)
            elif action == "grant_premium":
                res = admin.set_premium(email, True)
            elif action == "revoke_premium":
                res = admin.set_premium(email, False)
            elif action == "grant_founding":
                res = admin.set_founding(email, True)
            elif action == "revoke_founding":
                res = admin.set_founding(email, False)
            elif action == "delete":
                account.delete_by_email(email)
                return self._send(200, {"ok": True, "deleted": True})
            elif action == "relink_subscription":
                # Move an active Stripe link between two of the customer's own
                # accounts (paid-on-one, logs-into-another). from/to are user ids.
                try:
                    from_id = int(data.get("from"))
                    to_id = int(data.get("to"))
                except (TypeError, ValueError):
                    return self._send(400, {"error": "from and to (account ids) are required"})
                return self._send(200, {"ok": True, "relink": admin.relink_subscription(from_id, to_id)})
            else:
                return self._send(400, {"error": "unknown action"})
        except ValueError as e:
            return self._send(404, {"error": str(e)})
        self._send(200, {"ok": True, "user": res})

    # ---- Winter Arc (seasonal) ----
    def _winterarc_start(self, data):
        u = self._require_user()
        if not u:
            return
        self._send(200, {"ok": True, "state": winterarc.start(u["id"])})

    def _winterarc_complete(self, data):
        u = self._require_user()
        if not u:
            return
        try:
            res = winterarc.complete_day(u["id"], data.get("day"))
        except winterarc.WinterArcError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, {"ok": True, **res})

    def _winterarc_launch(self, data):
        """Admin-only, intentional launch of the Winter Arc announcement email.
        Gated: the seasonal feature must be enabled; test_mode restricts to the
        configured test recipients; the per-recipient ledger makes it idempotent."""
        if not self._require_admin():
            return
        test_mode = bool(data.get("test_mode", True))   # default SAFE: test only
        try:
            report = winterarc_email.launch_campaign(test_mode=test_mode)
        except winterarc_email.CampaignError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, {"ok": True, "report": report})

    def _winterupdate_test(self, data):
        """Admin-only: send ONE Winter Update test email to the signed-in admin
        (or an explicit `to`). Never logged in the ledger, so it doesn't affect
        the real audience or dedupe. Uses the approved design (variant 'a')."""
        u = self._require_admin()
        if not u:
            return
        to = str(data.get("to", "")).strip().lower() or u["email"]
        variant = str(data.get("variant", "a")).strip() or "a"
        subject = data.get("subject")  # None → the approved default subject
        try:
            res = winter_update_email.send_test(
                to, variant=variant, subject=(str(subject) if subject else None))
        except Exception as e:  # noqa: BLE001 — surface provider errors cleanly
            print(f"[caloria][winterupdate] test email failed: {e}")
            return self._send(503, {"error": "The test email could not be sent. Please try again."})
        self._send(200, res)

    def _winterupdate_launch(self, data):
        """Admin-only, intentional launch of the Winter Update broadcast.
        Gated: WINTER_UPDATE_ENABLED must be true; test_mode (default True)
        restricts to the configured test recipients; the per-recipient ledger
        makes it idempotent. `exclude_subscribers` defaults True (active
        subscribers are left out, per the approved audience)."""
        if not self._require_admin():
            return
        test_mode = bool(data.get("test_mode", True))          # default SAFE: test only
        exclude_subscribers = bool(data.get("exclude_subscribers", True))
        variant = str(data.get("variant", "a")).strip() or "a"  # approved design
        limit = data.get("limit")
        try:
            report = winter_update_email.launch_campaign(
                test_mode=test_mode, limit=limit,
                exclude_subscribers=exclude_subscribers, variant=variant)
        except winter_update_email.CampaignError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, {"ok": True, "report": report})

    def _admin_email_test(self, data):
        """Send a single retention email to an account (admin only) to verify delivery."""
        if not self._require_admin():
            return
        email = str(data.get("email", "")).strip().lower()
        kind = str(data.get("type", "")).strip()
        with db.cursor() as c:
            row = c.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if not row:
            return self._send(404, {"error": "No user with that email."})
        try:
            res = mailer.send_one(row["id"], kind, force=True)
        except Exception as e:  # noqa: BLE001
            return self._send(503, {"error": f"Email send failed: {e}"})
        self._send(200, res)

    # ---- community (Supermodel Wellness Club) ----
    def _community_post(self, data):
        u = self._require_user()
        if not u:
            return
        # Rate-limit posting to curb spam/abuse.
        ok, _ = ratelimit.check("community_post", str(u["id"]))
        if not ok:
            return self._send(429, {"error": "You’re posting too fast. Please wait a moment."})
        community.ensure_profile(u)
        try:
            pid = community.create_post(
                u["id"], str(data.get("type", "win")), data.get("text", ""),
                data.get("image"), data.get("image2"),
            )
        except community.CommunityError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, {"ok": True, "id": pid})

    def _community_like(self, data):
        u = self._require_user()
        if not u:
            return
        try:
            res = community.toggle_like(u["id"], int(data.get("post_id", 0)))
        except community.CommunityError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, res)

    def _community_comment(self, data):
        u = self._require_user()
        if not u:
            return
        ok, _ = ratelimit.check("community_comment", str(u["id"]))
        if not ok:
            return self._send(429, {"error": "You’re commenting too fast. Please wait a moment."})
        community.ensure_profile(u)
        pid = int(data.get("post_id", 0))
        try:
            community.add_comment(u["id"], pid, data.get("text", ""))
        except community.CommunityError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, {"ok": True, "comments": community.comments(pid, viewer_id=u["id"])})

    def _community_report(self, data):
        u = self._require_user()
        if not u:
            return
        ok, _ = ratelimit.check("community_report", str(u["id"]))
        if not ok:
            return self._send(429, {"error": "Too many reports. Please try again later."})
        try:
            res = community.report_content(
                u["id"], str(data.get("content_type", "")),
                content_id=int(data["content_id"]) if data.get("content_id") else None,
                reported_user_id=int(data["reported_user_id"]) if data.get("reported_user_id") else None,
                reason=str(data.get("reason", "other")),
                description=data.get("description", ""),
            )
        except community.CommunityError as e:
            return self._send(e.code, {"error": e.message})
        msg = "You’ve already reported this." if res.get("already") else \
            "Thanks — our team will review this report."
        self._send(200, {"ok": True, "message": msg})

    def _community_block(self, data):
        u = self._require_user()
        if not u:
            return
        try:
            res = community.block_user(u["id"], int(data.get("user_id", 0)))
        except community.CommunityError as e:
            return self._send(e.code, {"error": e.message})
        self._send(200, {**res, "message": "User blocked."})

    def _community_unblock(self, data):
        u = self._require_user()
        if not u:
            return
        self._send(200, {**community.unblock_user(u["id"], int(data.get("user_id", 0))),
                         "message": "User unblocked."})

    def _community_follow(self, data):
        u = self._require_user()
        if not u:
            return
        self._send(200, community.toggle_follow(u["id"], int(data.get("user_id", 0))))

    def _community_save_profile(self, data):
        u = self._require_user()
        if not u:
            return
        community.ensure_profile(u)
        self._send(200, {"profile": community.update_profile(
            u["id"], data.get("username"), data.get("bio"), data.get("avatar"), data.get("avatar_img"))})

    def _admin_report_action(self, data):
        u = self._require_admin()
        if not u:
            return
        try:
            res = admin.report_action(
                u, int(data.get("report_id", 0)), str(data.get("action", "")),
                note=data.get("note", ""), suspend_days=int(data.get("suspend_days", 7)),
            )
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        self._send(200, res)

    # ---- billing ----
    def _checkout(self, data):
        u = self._require_user()
        if not u:
            return
        if not self._require_verified(u):
            return
        interval = data.get("interval", "monthly")
        redemption_id = data.get("redemption_id")
        # Double-charge guard: a customer who already holds a LIVE active/trialing
        # subscription must not be able to start a second checkout (confused click,
        # second tab, direct API call) and be billed twice / get a duplicate sub.
        # Canceled / lapsed customers are allowed through to re-subscribe.
        if billing.has_live_active_subscription(u):
            return self._send(409, {
                "error": "You already have an active Caloria membership.",
                "already_subscribed": True,
            })
        # Lucky Wheel promo: re-validate the won offer on the BACKEND before checkout
        # (eligibility, not expired, not already used). This is the binding
        # new-customer gate — cookies/incognito can't bypass it. On success the
        # interval is pinned to the won prize and a one-time coupon is applied; the
        # promo checkout carries NO free trial. NEVER trust a client-supplied price.
        promo = None
        if redemption_id:
            try:
                promo = wheel.validate_redemption(redemption_id, u)
                interval = promo["interval"]
            except wheel.WheelError as e:
                # The offer can't be applied — tell the frontend so it drops the promo
                # and continues at the regular price instead of charging the wrong one.
                return self._send(409, {"error": str(e), "promo_invalid": True})
        # Starter is a one-time ENTRY offer — enforce eligibility on the server so
        # an existing/returning user can't buy it via a direct API call.
        if interval == "starter" and not auth.starter_eligible(u):
            return self._send(403, {"error": "The Starter plan is only available to new members."})
        # No currency handling here — Stripe Adaptive Pricing presents each
        # customer their local currency at checkout from the single base price.
        try:
            # Pass the AUTHORITATIVE full user row `u` (it carries created_at /
            # trial_used / subscribed_at / stripe_subscription) and the eligibility
            # decision computed on it. This is what guarantees a genuinely new user
            # receives the 3-day trial and a returning user is charged immediately —
            # never the reverse. (Previously public_user(u), a trimmed dict, was
            # passed, which made create_checkout mis-judge everyone ineligible.)
            # `promo` (when present) applies the won discount and bypasses the trial
            # for THIS checkout only — the regular trial path is untouched.
            url = billing.create_checkout(
                u, interval,
                return_base=self.headers.get("Origin", ""),
                trial_eligible=auth.trial_eligible(u),
                promo=promo,
            )
        except billing.BillingError as e:
            return self._send(503, {"error": str(e)})
        try:  # additive: arms the abandoned-checkout email (Email B) for this user
            recovery.record_checkout_started(u["id"], interval)
        except Exception as e:  # noqa: BLE001 — must never break checkout
            print(f"[caloria][recovery] record_checkout_started failed: {e}")
        if promo:
            try:
                wheel.log_event("checkout_opened", redemption_id=promo["redemption_id"],
                                prize=promo["prize"])
            except Exception:  # noqa: BLE001
                pass
        self._send(200, {"url": url})

    def _billing_confirm(self, data):
        """Post-checkout: activate Premium immediately by verifying the session
        with Stripe (webhook-independent). Returns the refreshed user."""
        u = self._require_user()
        if not u:
            return
        try:
            billing.confirm_checkout(u, str(data.get("session_id", "")))
        except Exception as e:  # noqa: BLE001 — never 500 the return flow
            print(f"[caloria] billing confirm error: {e}")
        try:  # additive: close the abandoned-checkout window on the success return
            recovery.mark_checkout_completed(u["id"])
        except Exception as e:  # noqa: BLE001
            print(f"[caloria][recovery] mark_checkout_completed failed: {e}")
        self._send(200, {"user": auth.public_user(self._user())})   # refreshed post-activation

    def _billing_portal(self, data):
        u = self._require_user()
        if not u:
            return
        try:
            url = billing.create_portal(u)
        except billing.BillingError as e:
            return self._send(503, {"error": str(e)})
        self._send(200, {"url": url})

    def _webhook(self):
        raw = self._raw_body()
        sig = self.headers.get("Stripe-Signature", "")
        try:
            event = billing.verify_and_parse(raw, sig)
            billing.handle_event(event)
        except billing.BillingError as e:
            return self._send(400, {"error": str(e)})
        # Additive (post-billing): close the abandoned-checkout window so Email B
        # is suppressed. Suppression also reads live user state, so this is only
        # bookkeeping; billing.handle_event above is the source of truth.
        try:
            if event.get("type") == "checkout.session.completed":
                ref = (event.get("data", {}).get("object", {}) or {}).get("client_reference_id")
                if ref and str(ref).isdigit():
                    recovery.mark_checkout_completed(int(ref))
        except Exception as e:  # noqa: BLE001
            print(f"[caloria][recovery] mark_checkout_completed failed: {e}")
        self._send(200, {"received": True})

    def _rc_webhook(self):
        """RevenueCat webhook — the durable source of truth for IAP entitlements
        (renewals, expirations, refunds, cross-device). Verified by the shared
        Authorization secret configured in the RevenueCat dashboard."""
        raw = self._raw_body()
        try:
            if not revenuecat.verify_webhook_auth(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "bad webhook auth"})
        except revenuecat.RevenueCatError as e:
            return self._send(503, {"error": str(e)})
        try:
            payload = json.loads(raw.decode() or "{}")
        except (json.JSONDecodeError, ValueError):
            return self._send(400, {"error": "invalid JSON body"})
        try:
            revenuecat.handle_event(payload)
        except Exception as e:  # noqa: BLE001 — never 500 a webhook; RC would retry-storm
            print(f"[caloria][rc] webhook handling error: {e}")
        self._send(200, {"received": True})

    def _iap_sync(self, data):
        """Post-purchase: verify the signed-in user's entitlements directly with
        RevenueCat and unlock immediately (webhook-independent), then return the
        refreshed user — mirrors the Stripe confirm flow."""
        u = self._require_user()
        if not u:
            return
        try:
            revenuecat.sync_subscriber(u)
        except Exception as e:  # noqa: BLE001 — never 500 the return flow
            print(f"[caloria][rc] iap sync error: {e}")
        self._send(200, {"user": auth.public_user(self._user())})   # refreshed post-activation


def main():
    db.init_db()
    usage.init()
    club.init()   # backfill canonical emails for pre-existing club members
    # Retention-email scheduler (daemon). Only auto-sends when EMAIL_RETENTION_ENABLED.
    threading.Thread(target=mailer.run_scheduler, daemon=True).start()
    # Recovery/conversion-email scheduler (daemon). Only auto-sends when
    # RECOVERY_EMAILS_ENABLED (default OFF); in test mode delivery is restricted
    # to RECOVERY_TEST_EMAILS so nothing can escape before production approval.
    threading.Thread(target=recovery.run_scheduler, daemon=True).start()
    # Automated PUSH retention scheduler (daemon). Only auto-sends when
    # PUSH_CAMPAIGNS_ENABLED (default OFF) AND APNs is configured; when
    # PUSH_TEST_USER_IDS is set, only those users are targeted (dev-safe).
    import pushengine
    threading.Thread(target=pushengine.run_scheduler, daemon=True).start()
    httpd = ThreadingHTTPServer((config.HOST, config.PORT), Handler)
    print(f"Caloria API on http://{config.HOST}:{config.PORT}")
    print(f"  OpenAI: {'configured' if config.openai_ready() else 'NOT configured'} "
          f"(vision: {config.OPENAI_VISION_MODEL}, text: {config.OPENAI_TEXT_MODEL})")
    print(f"  USDA:   {'DEMO_KEY (rate-limited)' if config.USDA_API_KEY == 'DEMO_KEY' else 'configured'}")
    if config.stripe_ready():
        mode = billing._key_mode()
        print(f"  Stripe: configured ({mode} mode)")
        prod = "caloriaclub.com" in (config.APP_BASE_URL or "")
        if prod and mode == "test":
            print("  [WARNING] Production APP_BASE_URL with a TEST Stripe key — real "
                  "payments will fail. Use sk_live_… and live Price IDs in production.")
        elif not prod and mode == "live":
            print("  [WARNING] LIVE Stripe key on a non-production APP_BASE_URL — this can "
                  "create REAL charges. Use sk_test_… outside production.")
    else:
        print("  Stripe: NOT configured")
    print(f"  Email:  {'Resend configured' if config.email_ready() else 'NOT configured (links logged to console)'}")
    print(f"  Turnstile: {turnstile.status_note()}")
    if config.REQUIRE_TURNSTILE and not turnstile.enabled():
        print("  [WARNING] REQUIRE_TURNSTILE=true but no secret set — signup/login "
              "will fail closed until TURNSTILE_SECRET is configured.")
    ks = " [KILL SWITCH ON — auth emails blocked]" if config.AUTH_EMAIL_KILL_SWITCH else ""
    print(f"  Email guard: global {config.AUTH_EMAIL_HOURLY_MAX}/hr, {config.AUTH_EMAIL_DAILY_MAX}/day; "
          f"per-recipient {config.VERIFY_EMAIL_HOURLY_MAX}/hr; "
          f"per-IP {config.EMAIL_REQ_PER_IP_SHORT}/{config.EMAIL_REQ_PER_IP_SHORT_WIN}s,"
          f"{config.EMAIL_REQ_PER_IP_HOUR}/hr{ks}")
    if config.RECOVERY_EMAILS_ENABLED:
        tm = (f"TEST MODE → {len(config.RECOVERY_TEST_EMAILS)} inbox(es) only"
              if config.RECOVERY_TEST_EMAILS else "LIVE (all recipients)")
        print(f"  Recovery emails: ENABLED [{tm}] — A@{config.RECOVERY_EMAIL_A_MINUTES}m "
              f"B@{config.RECOVERY_EMAIL_B_MINUTES}m C@{config.RECOVERY_EMAIL_C_MINUTES}m, "
              f"tick {config.RECOVERY_TICK_SECONDS}s, max {config.RECOVERY_MAX_PER_TICK}/tick")
    else:
        print("  Recovery emails: disabled (RECOVERY_EMAILS_ENABLED=false)")
    print(f"  Verify required: {config.REQUIRE_EMAIL_VERIFICATION}  |  DEV_UNLIMITED: {config.DEV_UNLIMITED}")
    print(f"  CORS origin: {config.ALLOWED_ORIGIN}")
    print(f"  Meal images: {'on' if images.available() else 'off'}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")


if __name__ == "__main__":
    main()
