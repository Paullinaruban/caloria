"""SQLite storage for Caloria.

Tables:
  users        — accounts, plan, scan usage, profile, targets
  sessions     — bearer tokens
  meals        — server-side meal history per user
  usda_cache   — cached USDA per-100g lookups
  corrections  — user portion corrections (learning loop)
  kv           — small key/value store (e.g. auto-created Stripe price ids)

For production scale, swap the connection factory for Postgres — the queries
are standard SQL.
"""
import sqlite3
import threading
from contextlib import contextmanager

import config

_lock = threading.Lock()


def _connect():
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def cursor():
    with _lock:
        conn = _connect()
        try:
            yield conn.cursor()
            conn.commit()
        finally:
            conn.close()


def _add_column(c, table, col, decl):
    cols = [r["name"] for r in c.execute(f"PRAGMA table_info({table})")]
    if col not in cols:
        c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def init_db() -> None:
    with cursor() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                email         TEXT UNIQUE NOT NULL,
                name          TEXT,
                pw_salt       TEXT NOT NULL,
                pw_hash       TEXT NOT NULL,
                plan          TEXT NOT NULL DEFAULT 'free',
                scans_used    INTEGER NOT NULL DEFAULT 0,
                stripe_customer TEXT,
                profile_json  TEXT,
                targets_json  TEXT,
                created_at    TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS sessions (
                token      TEXT PRIMARY KEY,
                user_id    INTEGER NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS meals (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                name        TEXT,
                image       TEXT,
                data_json   TEXT NOT NULL,
                created_at  TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_meals_user ON meals(user_id)")
        c.execute(
            """CREATE TABLE IF NOT EXISTS usda_cache (
                query        TEXT PRIMARY KEY,
                fdc_id       INTEGER,
                description  TEXT,
                data_type    TEXT,
                kcal_100g    REAL,
                protein_100g REAL,
                carbs_100g   REAL,
                fat_100g     REAL,
                fiber_100g   REAL,
                sugar_100g   REAL,
                sodium_100g  REAL,
                fetched_at   TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        # Migrate older caches that predate sugar/sodium.
        _add_column(c, "usda_cache", "sugar_100g", "REAL")
        _add_column(c, "usda_cache", "sodium_100g", "REAL")
        c.execute(
            """CREATE TABLE IF NOT EXISTS corrections (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                ingredient       TEXT NOT NULL,
                predicted_grams  REAL NOT NULL,
                corrected_grams  REAL NOT NULL,
                created_at       TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_corr_ingredient ON corrections(ingredient)")
        c.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")

        # --- launch hardening: email verification, billing status, sessions ---
        _add_column(c, "users", "email_verified", "INTEGER NOT NULL DEFAULT 0")
        _add_column(c, "users", "subscription_status", "TEXT")     # active|trialing|past_due|canceled
        _add_column(c, "users", "stripe_subscription", "TEXT")     # sub_...
        _add_column(c, "users", "plan_interval", "TEXT")           # monthly|yearly (captured at checkout)
        _add_column(c, "users", "subscribed_at", "TEXT")           # ISO ts of first paid checkout
        _add_column(c, "users", "active", "INTEGER NOT NULL DEFAULT 1")  # admin can deactivate
        # --- In-App Purchase (RevenueCat) — iOS now, Google Play later. Kept
        # separate from the Stripe columns so the two billing sources never
        # clobber each other; access is still the single `plan` flag. ---
        _add_column(c, "users", "iap_provider", "TEXT")            # app_store|play_store
        _add_column(c, "users", "iap_active", "INTEGER NOT NULL DEFAULT 0")
        _add_column(c, "users", "iap_product", "TEXT")             # product identifier
        _add_column(c, "users", "iap_expires_at", "TEXT")          # ISO ts of current period end
        # Apple originalTransactionId — stored at first grant so App Store Server
        # Notifications V2 (renewals/cancellations/refunds/expiry) can be mapped back
        # to this account across devices.
        _add_column(c, "users", "iap_original_tx", "TEXT")
        # Lucky Wheel gating: set when a user dismisses the STANDARD paywall without
        # purchasing. The wheel is shown on a later app launch only to users who
        # dismissed the paywall AND are still eligible (new, unsubscribed, no prize).
        _add_column(c, "users", "paywall_dismissed_at", "TEXT")    # ISO ts of standard-paywall dismissal
        # Founding Member badge (private launch) — permanent once set. See
        # config.FOUNDING_MEMBER_EMAILS and auth.grant_founding_if_invited().
        _add_column(c, "users", "founding_member", "INTEGER NOT NULL DEFAULT 0")
        _add_column(c, "users", "founding_member_at", "TEXT")
        # Last REAL app activity (ISO UTC) — set when the app opens / comes to the
        # foreground. Drives the push inactivity engine (24h/3d/7d/14d), so merely
        # opening the app counts as active and resets re-engagement, independent of
        # whether the user logged anything.
        _add_column(c, "users", "last_seen_at", "TEXT")
        # Consent evidence captured at signup (auditable).
        _add_column(c, "users", "terms_accepted", "INTEGER NOT NULL DEFAULT 0")
        _add_column(c, "users", "privacy_accepted", "INTEGER NOT NULL DEFAULT 0")
        _add_column(c, "users", "policy_version", "TEXT")
        _add_column(c, "users", "policy_accepted_at", "TEXT")
        # Billing event log — powers subscription history & failed-payment views.
        c.execute(
            """CREATE TABLE IF NOT EXISTS billing_events (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER,
                customer   TEXT,
                type       TEXT,
                status     TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_billing_customer ON billing_events(customer)")
        # Secure, single-use, time-limited tokens for email verify + password reset.
        c.execute(
            """CREATE TABLE IF NOT EXISTS account_tokens (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER NOT NULL,
                kind       TEXT NOT NULL,        -- 'verify' | 'reset'
                token_hash TEXT NOT NULL,        -- sha256(raw token); raw never stored
                expires_at TEXT NOT NULL,        -- ISO-8601 UTC
                used_at    TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_token_hash ON account_tokens(token_hash)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_token_user ON account_tokens(user_id, kind)")
        # Failed-attempt counter for 6-digit verification codes (brute-force guard).
        _add_column(c, "account_tokens", "attempts", "INTEGER NOT NULL DEFAULT 0")
        # Achievement unlocks — records the first time a user earns each badge,
        # so we can show unlock dates and surface "new badge" celebrations.
        c.execute(
            """CREATE TABLE IF NOT EXISTS achievements (
                user_id     INTEGER NOT NULL,
                key         TEXT NOT NULL,
                unlocked_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, key)
            )"""
        )
        # Daily Ritual — one row per user per day (morning check-in + evening reflection).
        c.execute(
            """CREATE TABLE IF NOT EXISTS daily_rituals (
                user_id    INTEGER NOT NULL,
                date       TEXT NOT NULL,
                energy     TEXT, mood TEXT, sleep TEXT, hydration TEXT,
                reflection TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, date)
            )"""
        )
        # Streak freezes — a "freeze" protects one missed day (1 free per week).
        c.execute(
            """CREATE TABLE IF NOT EXISTS streak_freezes (
                user_id    INTEGER NOT NULL,
                date       TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, date)
            )"""
        )
        # In-app notification log — enforces per-key cooldowns + seen-state so
        # the same message doesn't repeat daily and the badge isn't always on.
        c.execute(
            """CREATE TABLE IF NOT EXISTS notification_log (
                user_id    INTEGER NOT NULL,
                key        TEXT NOT NULL,
                last_shown TEXT,
                PRIMARY KEY (user_id, key)
            )"""
        )
        # APNs device tokens for user-facing push. One row per device token; a token
        # is unique (re-registering updates its user/environment/timestamp).
        c.execute(
            """CREATE TABLE IF NOT EXISTS device_tokens (
                token       TEXT PRIMARY KEY,
                user_id     INTEGER,
                platform    TEXT NOT NULL DEFAULT 'ios',
                environment TEXT NOT NULL DEFAULT 'sandbox',
                updated_at  TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_device_tokens_user ON device_tokens(user_id)")
        # Per-user PUSH notification preferences (master toggle + six categories,
        # quiet hours, and the user's IANA timezone). One row per user; absent row
        # means "all defaults on". See pushprefs.py for defaults + accessors.
        c.execute(
            """CREATE TABLE IF NOT EXISTS push_prefs (
                user_id               INTEGER PRIMARY KEY,
                master                INTEGER NOT NULL DEFAULT 1,
                daily_motivation      INTEGER NOT NULL DEFAULT 1,
                meal_tracking         INTEGER NOT NULL DEFAULT 1,
                hydration             INTEGER NOT NULL DEFAULT 1,
                workout_reminders     INTEGER NOT NULL DEFAULT 1,
                coach_checkin         INTEGER NOT NULL DEFAULT 1,
                streaks_achievements  INTEGER NOT NULL DEFAULT 1,
                feature_discovery     INTEGER NOT NULL DEFAULT 1,
                subscription_retention INTEGER NOT NULL DEFAULT 1,
                quiet_start           INTEGER NOT NULL DEFAULT 21,  -- local hour quiet begins
                quiet_end             INTEGER NOT NULL DEFAULT 8,   -- local hour quiet ends
                timezone              TEXT,                         -- IANA, e.g. America/New_York
                tone                  TEXT NOT NULL DEFAULT 'sassy',-- copy personality: sweet|sassy|roast
                updated_at            TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        # Per-user AUTOMATIC tone rotation state (no user-facing tone choice). `pos`
        # advances only after a notification is successfully delivered (see
        # pushengine), so the Sweet/Sweet/Sassy cadence survives app + backend
        # restarts and never resets when the user opens the app.
        c.execute(
            """CREATE TABLE IF NOT EXISTS push_rotation (
                user_id     INTEGER PRIMARY KEY,
                pos         INTEGER NOT NULL DEFAULT 0,  -- cycle index (monotonic)
                last_tone   TEXT,                        -- last delivered tone
                updated_at  TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        # PUSH delivery history + idempotency. dedup_key = category/trigger + period
        # (date or ISO-week); the UNIQUE(user_id, dedup_key) index makes every send
        # claim its slot exactly once (INSERT OR IGNORE), so a scheduler restart or a
        # double tick can never double-send. Also powers admin delivery stats.
        c.execute(
            """CREATE TABLE IF NOT EXISTS push_history (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                category    TEXT NOT NULL,
                trigger_key TEXT NOT NULL,
                dedup_key   TEXT NOT NULL,
                title       TEXT,
                body        TEXT,
                deep_link   TEXT,
                status      TEXT NOT NULL DEFAULT 'queued',  -- queued|sent|failed|skipped
                detail      TEXT,
                attempted   INTEGER NOT NULL DEFAULT 0,
                delivered   INTEGER NOT NULL DEFAULT 0,
                created_at  TEXT DEFAULT CURRENT_TIMESTAMP,
                sent_at     TEXT
            )"""
        )
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_push_hist_dedup ON push_history(user_id, dedup_key)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_push_hist_user ON push_history(user_id, created_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_push_hist_cat ON push_history(category, created_at)")
        # Engagement: set when the user taps the notification (open-tracking +
        # adaptive frequency for users who consistently ignore).
        _add_column(c, "push_history", "opened_at", "TEXT")
        # New per-category toggles for existing push_prefs rows (default ON, like the
        # rest), so upgrading users keep every category enabled until they opt out.
        _add_column(c, "push_prefs", "hydration", "INTEGER NOT NULL DEFAULT 1")
        _add_column(c, "push_prefs", "coach_checkin", "INTEGER NOT NULL DEFAULT 1")
        # Selectable notification tone (copy personality): sweet | sassy | roast.
        # Default 'sassy' (product default for new users).
        _add_column(c, "push_prefs", "tone", "TEXT NOT NULL DEFAULT 'sassy'")
        # Retention-email log — dedupes sends (one per user/type/period).
        c.execute(
            """CREATE TABLE IF NOT EXISTS email_log (
                user_id    INTEGER NOT NULL,
                type       TEXT NOT NULL,
                period     TEXT NOT NULL,
                sent_at    TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, type, period)
            )"""
        )
        # --- Caloria Club: Founding Members + referrals (see club.py) ---
        c.execute(
            """CREATE TABLE IF NOT EXISTS club_members (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                email          TEXT UNIQUE NOT NULL,
                referral_code  TEXT UNIQUE NOT NULL,
                referred_by    TEXT,                         -- referrer's code
                referral_count INTEGER NOT NULL DEFAULT 0,
                welcome_sent   INTEGER NOT NULL DEFAULT 0,
                created_at     TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        # Ranking index — position lookups stay fast as the club grows.
        c.execute("CREATE INDEX IF NOT EXISTS idx_club_rank "
                  "ON club_members(referral_count DESC, id ASC)")
        # Founding-member onboarding answers (goal / struggle / excited feature),
        # captured right after the email step and shown in the admin panel.
        _add_column(c, "club_members", "goal", "TEXT")
        _add_column(c, "club_members", "struggle", "TEXT")
        _add_column(c, "club_members", "excited", "TEXT")
        # One-click unsubscribe (required for marketing broadcasts).
        _add_column(c, "club_members", "unsubscribed", "INTEGER NOT NULL DEFAULT 0")
        # Canonical address (plus-tags stripped, gmail dots removed) — dedupes
        # referral farming via girl+1@gmail.com / girl+2@gmail.com aliases.
        # Backfilled by club.init() at startup.
        _add_column(c, "club_members", "canonical", "TEXT")
        c.execute("CREATE INDEX IF NOT EXISTS idx_club_canonical ON club_members(canonical)")
        # Founder-update broadcast log (progress + history for the admin panel).
        c.execute(
            """CREATE TABLE IF NOT EXISTS club_updates (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                subject    TEXT NOT NULL,
                body       TEXT NOT NULL,
                total      INTEGER NOT NULL DEFAULT 0,
                sent       INTEGER NOT NULL DEFAULT 0,
                failed     INTEGER NOT NULL DEFAULT 0,
                status     TEXT NOT NULL DEFAULT 'sending',  -- sending | interrupted | done
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        # Broadcast hardening: audience segment + resume watermark. A campaign
        # that dies mid-send resumes from last_member_id — no duplicate emails.
        _add_column(c, "club_updates", "audience", "TEXT NOT NULL DEFAULT 'all'")
        _add_column(c, "club_updates", "last_member_id", "INTEGER NOT NULL DEFAULT 0")
        # Pre-built campaign templates ('tomorrow' | 'early_access'); '' = a
        # free-form founder update. Determines which HTML template is rendered.
        _add_column(c, "club_updates", "campaign", "TEXT NOT NULL DEFAULT ''")
        # Per-recipient record of pre-built campaigns already delivered, so
        # pressing "Send" twice never emails the same person the same campaign
        # again (idempotent across separate button presses).
        c.execute(
            """CREATE TABLE IF NOT EXISTS club_campaign_sends (
                email      TEXT NOT NULL,
                campaign   TEXT NOT NULL,
                sent_at    TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (email, campaign)
            )"""
        )

        # --- Winter Arc (seasonal 30-day journey) ---
        # One row per user holds their whole progress. completed_days /
        # earned_rewards are JSON arrays; the server is the single source of
        # truth (never trusts the client for availability or rewards).
        c.execute(
            """CREATE TABLE IF NOT EXISTS winter_arc (
                user_id        INTEGER PRIMARY KEY,
                started_at     TEXT NOT NULL,
                completed_days TEXT NOT NULL DEFAULT '[]',   -- JSON array of day numbers
                earned_rewards TEXT NOT NULL DEFAULT '[]',   -- JSON array of reward ids
                status         TEXT NOT NULL DEFAULT 'in_progress',  -- in_progress | completed
                version        TEXT,
                updated_at     TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        # Product-announcement unsubscribe (separate from transactional email):
        # one-click opt-out that the Winter Arc launch campaign honours.
        _add_column(c, "users", "broadcast_unsubscribed", "INTEGER NOT NULL DEFAULT 0")
        # Launch-campaign status (one row per campaign id) with a resume
        # watermark so an interrupted send continues without re-emailing anyone.
        c.execute(
            """CREATE TABLE IF NOT EXISTS winter_arc_campaign (
                campaign     TEXT PRIMARY KEY,
                total        INTEGER NOT NULL DEFAULT 0,
                sent         INTEGER NOT NULL DEFAULT 0,
                failed       INTEGER NOT NULL DEFAULT 0,
                skipped      INTEGER NOT NULL DEFAULT 0,
                status       TEXT NOT NULL DEFAULT 'pending',  -- pending|sending|done|interrupted
                test_mode    INTEGER NOT NULL DEFAULT 0,
                last_user_id INTEGER NOT NULL DEFAULT 0,
                started_at   TEXT,
                finished_at  TEXT
            )"""
        )
        # Per-recipient ledger — PK makes the launch send idempotent across
        # retries and repeated launch presses (never emails the same user twice).
        c.execute(
            """CREATE TABLE IF NOT EXISTS winter_arc_sends (
                user_id    INTEGER NOT NULL,
                campaign   TEXT NOT NULL,
                status     TEXT NOT NULL DEFAULT 'sent',   -- sent | failed
                sent_at    TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, campaign)
            )"""
        )

        # --- Caloria Starter (entry plan) ---
        # One-time eligibility: a user may take the Starter entry offer only once,
        # and only before they've ever subscribed. Set when a Starter checkout
        # completes; checked when deciding whether to offer Starter.
        _add_column(c, "users", "starter_used", "INTEGER NOT NULL DEFAULT 0")
        # Dedupe ledger for the "your first month ended" expiration email (so a
        # duplicate subscription.deleted webhook never emails twice).
        c.execute(
            """CREATE TABLE IF NOT EXISTS starter_expiry_sends (
                user_id    INTEGER PRIMARY KEY,
                sent_at    TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        # One-trial-per-account guard (mirrors starter_used). Set when a trialing
        # subscription is first granted; checked so a user can't restart a trial.
        _add_column(c, "users", "trial_used", "INTEGER NOT NULL DEFAULT 0")
        # Cross-account trial-abuse ledger: the card fingerprint (stable across
        # Stripe customers for the same physical card) of every payment method that
        # has already consumed a 3-day trial. A trial started on a NEW account whose
        # card matches an entry here is ended immediately (charged now) rather than
        # granting a second free trial. Best-effort deterrent — a different card on a
        # new email will not match (see billing._customer_card_fingerprint).
        c.execute(
            """CREATE TABLE IF NOT EXISTS trial_fingerprints (
                fingerprint TEXT PRIMARY KEY,
                user_id     INTEGER,
                customer    TEXT,
                created_at  TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        # The specific subscription that first claimed this card (audit trail for the
        # one-trial-per-card guard). Additive; existing rows get NULL.
        _add_column(c, "trial_fingerprints", "subscription", "TEXT")
        # Webhook de-duplication ledger. Stripe can deliver the SAME event id more
        # than once (retries, at-least-once delivery); billing.handle_event claims
        # the id here so each event's side effects run at most once. The PRIMARY KEY
        # makes the claim atomic/race-safe across concurrent deliveries.
        c.execute(
            """CREATE TABLE IF NOT EXISTS processed_webhook_events (
                event_id   TEXT PRIMARY KEY,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        # --- Lucky Wheel promotional redemptions (new visitors) ----------------
        # One row per won offer. The BACKEND decides the prize (weighted) and writes
        # this row BEFORE the result is shown; the discount is re-validated here at
        # checkout, so clearing cookies / incognito cannot obtain a second/ineligible
        # promo. `status`: pending -> redeemed (on paid checkout) | expired. Prices
        # are USD cents. Additive + isolated: never touches users/billing directly.
        c.execute(
            """CREATE TABLE IF NOT EXISTS promo_redemptions (
                redemption_id      TEXT PRIMARY KEY,
                wheel_session      TEXT,
                user_id            INTEGER,
                email              TEXT,
                prize              TEXT NOT NULL,
                promo_price_cents  INTEGER,
                regular_price_cents INTEGER,
                coupon_id          TEXT,
                status             TEXT NOT NULL DEFAULT 'pending',
                stripe_session     TEXT,
                stripe_subscription TEXT,
                created_at         TEXT DEFAULT CURRENT_TIMESTAMP,
                expires_at         TEXT,
                redeemed_at        TEXT
            )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_promo_session ON promo_redemptions(wheel_session)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_promo_email ON promo_redemptions(email)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_promo_user ON promo_redemptions(user_id)")
        # --- Lucky Wheel funnel analytics -------------------------------------
        # Append-only event log for the wheel funnel (popup_shown, spin_initiated,
        # prize_selected, winning_shown, join_clicked, onboarding_started,
        # registration_completed, checkout_opened, payment_success/failed,
        # subscription_activated). Read by GET /api/admin/wheel for conversion rates.
        c.execute(
            """CREATE TABLE IF NOT EXISTS wheel_events (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                redemption_id TEXT,
                wheel_session TEXT,
                event         TEXT NOT NULL,
                prize         TEXT,
                meta_json     TEXT,
                created_at    TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_wheel_events_event ON wheel_events(event)")
        # Historical safeguard (one-time, idempotent, FLAG-ONLY). Every account that
        # ever subscribed is marked trial_used so it can NEVER be offered the 3-day
        # trial — independent of the created_at launch cutoff. This touches ONLY the
        # trial_used flag: no Stripe call, no plan change, no billing-date change, so
        # existing/active subscriptions are left completely untouched. The WHERE
        # clause makes it a no-op on every boot after the first.
        try:
            cur = c.execute(
                "UPDATE users SET trial_used = 1 "
                "WHERE trial_used = 0 "
                "AND (subscribed_at IS NOT NULL OR stripe_subscription IS NOT NULL)"
            )
            if cur.rowcount:
                print(f"[caloria] trial safeguard: marked {cur.rowcount} historical "
                      f"subscriber(s) trial_used=1 (flag only; no billing change)")
        except Exception as e:  # noqa: BLE001 — migration must never break boot
            print(f"[caloria] trial safeguard backfill skipped: {e}")
        # --- Onboarding leads (pre-account assessment + email) ---
        # A prospect who finished the 7-step assessment and gave an email but has
        # not created an account or paid yet. Keyed by an unguessable id so results
        # survive a refresh and the Stripe customer can later be matched back to the
        # assessment. Additive + isolated: never touches users/sessions/billing.
        c.execute(
            """CREATE TABLE IF NOT EXISTS leads (
                id              TEXT PRIMARY KEY,
                email           TEXT,
                profile_json    TEXT,
                targets_json    TEXT,
                stripe_customer TEXT,
                stripe_session  TEXT,
                status          TEXT NOT NULL DEFAULT 'new',
                created_at      TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at      TEXT
            )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_leads_email ON leads(email)")
        # --- Recovery & conversion funnel (additive, see recovery.py) ----------
        # Independent tracking of the three funnel stages so suppression is exact:
        #   • a lead (email captured, NO account)        -> Email A  (marketing)
        #   • a user who STARTED checkout, never paid     -> Email B  (abandoned)
        #   • a user registered but email NOT verified    -> Email C  (incomplete)
        # These columns never alter existing rows and are read-only w.r.t. billing.
        _add_column(c, "leads", "source", "TEXT")                     # where the lead came from
        _add_column(c, "leads", "marketing_consent", "INTEGER NOT NULL DEFAULT 0")  # explicit opt-in
        _add_column(c, "leads", "registered_user_id", "INTEGER")      # set once they create an account
        _add_column(c, "leads", "email_verified_at", "TEXT")          # set once that account verifies
        _add_column(c, "leads", "unsubscribed", "INTEGER NOT NULL DEFAULT 0")  # marketing opt-out
        # One open checkout attempt per user. started_at is set when the user asks
        # the server to create a Checkout Session; completion is inferred from the
        # live users row (the Stripe webhook maintains plan/subscription_status),
        # so billing.py is never touched. completed_at is best-effort bookkeeping.
        c.execute(
            """CREATE TABLE IF NOT EXISTS checkout_attempts (
                user_id      INTEGER PRIMARY KEY,
                interval     TEXT,
                started_at   TEXT DEFAULT CURRENT_TIMESTAMP,
                completed_at TEXT
            )"""
        )
        # Per-(entity, email) ledger — claim-before-send makes every recovery email
        # idempotent across retries, redeploys and repeated ticks. `ref` is the lead
        # id for Email A, or 'user:<id>' for Emails B and C. One send per (ref,type).
        c.execute(
            """CREATE TABLE IF NOT EXISTS recovery_email_sends (
                ref        TEXT NOT NULL,
                email_type TEXT NOT NULL,           -- 'email_a' | 'email_b' | 'email_c'
                status     TEXT NOT NULL DEFAULT 'sent',  -- sent | failed
                sent_at    TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (ref, email_type)
            )"""
        )


def touch_last_seen(user_id) -> None:
    """Record REAL app activity: set users.last_seen_at = now (UTC). Called when the
    app opens / foregrounds. Cheap + idempotent; a no-op for an unknown user."""
    if not user_id:
        return
    try:
        with cursor() as c:
            c.execute("UPDATE users SET last_seen_at=datetime('now') WHERE id=?", (user_id,))
    except Exception:  # noqa: BLE001 — activity tracking must never break a request
        pass


def kv_get(key: str):
    with cursor() as c:
        row = c.execute("SELECT v FROM kv WHERE k = ?", (key,)).fetchone()
    return row["v"] if row else None


def kv_set(key: str, value: str):
    with cursor() as c:
        c.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (key, value))
