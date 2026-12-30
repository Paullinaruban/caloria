"""pushengine.py — automated, behavior-based PUSH retention engine.

Evaluates each user's REAL activity and sends personalized notifications only when
the relevant action is actually incomplete. Reuses the APNs infra (apns/push),
preferences + quiet hours + timezone (pushprefs), and brand-voice copy (pushcopy).

Safety (mirrors the email schedulers):
  • OFF by default — nothing auto-sends unless config.push_campaigns_ready()
    (PUSH_CAMPAIGNS_ENABLED=true AND APNs configured).
  • When PUSH_TEST_USER_IDS is set, ONLY those users are targeted, so nothing can
    escape to real users during development.
  • Idempotent: every send claims a UNIQUE (user_id, dedup_key) row in push_history
    (INSERT OR IGNORE) BEFORE sending, so a restart or double-tick never double-sends.
  • Respects master switch + per-category toggles, quiet hours (local tz), and a
    per-user per-day marketing cap.
  • Never sends a workout reminder after the workout is completed; never nudges an
    action the user already did today.
"""
from __future__ import annotations

import datetime

import config
import db
import pushcopy
import pushprefs

try:
    import workout
except Exception:  # noqa: BLE001
    workout = None
try:
    import auth
except Exception:  # noqa: BLE001
    auth = None


# ---------------------------------------------------------------------------
# Activity signals (cheap per-user queries — no heavy journey.compute per tick).
# ---------------------------------------------------------------------------
def _d(s) -> str:
    return str(s)[:10] if s else ""


def signals(user_id: int, row=None) -> dict:
    today = datetime.date.today()
    with db.cursor() as c:
        if row is None:
            row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        meals = c.execute("SELECT created_at FROM meals WHERE user_id=?", (user_id,)).fetchall()
        rituals = c.execute("SELECT date FROM daily_rituals WHERE user_id=?", (user_id,)).fetchall()
        coach_n = c.execute("SELECT COUNT(*) n FROM coach_messages WHERE user_id=? AND role='user'",
                            (user_id,)).fetchone()
        coach_first = c.execute(
            "SELECT substr(MIN(created_at),1,10) d FROM coach_messages WHERE user_id=? AND role='user'",
            (user_id,)).fetchone()
        ach_today = c.execute(
            "SELECT key FROM achievements WHERE user_id=? AND substr(unlocked_at,1,10)=?",
            (user_id, today.isoformat())).fetchall()
    meal_days = {_d(r["created_at"]) for r in meals if r["created_at"]}
    checkin_days = {str(r["date"])[:10] for r in rituals if r["date"]}
    wk_days = set()
    wk_today = False
    has_plan = False
    if workout is not None:
        try:
            wk_days = {str(d)[:10] for d in workout.completion_days(user_id)}
            wk_today = workout.completed_today(user_id)
        except Exception:  # noqa: BLE001
            pass
        try:
            with db.cursor() as c:
                has_plan = c.execute("SELECT 1 FROM active_workout WHERE user_id=? LIMIT 1",
                                     (user_id,)).fetchone() is not None
        except Exception:  # noqa: BLE001
            has_plan = False

    # LOGGING activity (meals/check-ins/workouts) — drives the streak.
    active_days = meal_days | checkin_days | wk_days
    # TRUE app activity for the inactivity engine: logging OR simply opening the app
    # (users.last_seen_at, set on launch/foreground). So a user who opens the app but
    # logs nothing still counts as active and the re-engagement sequence resets.
    last_seen_day = _d(_get(row, "last_seen_at"))
    activity_days = active_days | ({last_seen_day} if last_seen_day else set())

    last_active = max(activity_days) if activity_days else None
    days_inactive = None
    if last_active:
        try:
            days_inactive = (today - datetime.date.fromisoformat(last_active)).days
        except ValueError:
            days_inactive = None

    # Consecutive-day streak ending today or yesterday (grace of one day). Based on
    # LOGGING activity only — merely opening the app does not inflate a streak.
    streak = 0
    probe = today if today.isoformat() in active_days else (today - datetime.timedelta(days=1))
    while probe.isoformat() in active_days:
        streak += 1
        probe -= datetime.timedelta(days=1)

    created = _d(row["created_at"]) if row else ""
    acct_age = None
    if created:
        try:
            acct_age = (today - datetime.date.fromisoformat(created)).days
        except ValueError:
            acct_age = None

    sub_at = _d(_get(row, "subscribed_at"))
    sub_age = None
    if sub_at:
        try:
            sub_age = (today - datetime.date.fromisoformat(sub_at)).days
        except ValueError:
            sub_age = None

    # Previous active day strictly before today → detect a RETURN after a gap.
    # Uses TRUE activity (app opens included) so returning to the app — not only
    # logging — counts as a return and stops re-engagement.
    prior_days = sorted(d for d in activity_days if d < today.isoformat())
    prev_active = prior_days[-1] if prior_days else None
    return_gap = None
    active_today = today.isoformat() in activity_days
    if active_today and prev_active:
        try:
            return_gap = (today - datetime.date.fromisoformat(prev_active)).days
        except ValueError:
            return_gap = None

    premium = bool(auth.is_premium(row)) if (auth and row is not None) else False
    status = str(_get(row, "subscription_status") or "").lower()

    # Behavior profile → drives personalized re-engagement + activation.
    meals_total = len(meals)
    used_scan = int(_get(row, "scans_used") or 0) > 0
    used_coach = int(coach_n["n"] if coach_n else 0) > 0
    did_workout = len(wk_days) > 0
    # Dominant prior interest, by strength of signal.
    if did_workout:
        dominant = "workout"
    elif meals_total > 0:
        dominant = "meal"
    elif used_coach:
        dominant = "coach"
    elif not used_scan:
        dominant = "scan"
    else:
        dominant = None

    # Inactivity escalation tier (one message per threshold crossing). Day 2 and the
    # 1-day gaps between tiers intentionally send nothing.
    di = days_inactive
    tier = None
    if di is not None:
        if di == 1:
            tier = "24h"
        elif 3 <= di < 7:
            tier = "3d"
        elif 7 <= di < 14:
            tier = "7d"
        elif di >= 14:
            tier = "14d"

    # Trial expiry (real timestamp only — never invented). iap_expires_at is the
    # current period end; during a trial that is the trial end.
    trial_expires = _d(_get(row, "iap_expires_at"))
    trial_days_left = None
    if trial_expires:
        try:
            trial_days_left = (datetime.date.fromisoformat(trial_expires) - today).days
        except ValueError:
            trial_days_left = None

    return {
        "today": today,
        "name": (row["name"] if row and _get(row, "name") else "") or "",
        "account_age_days": acct_age,
        "onboarded": bool(_get(row, "profile_json")),
        "premium": premium,
        "status": status,
        "is_trial": status == "trialing",
        "canceled": status in ("canceled", "cancelled"),
        "subscriber_age_days": sub_age,
        "scans_used": int(_get(row, "scans_used") or 0),
        "used_scan": used_scan,
        "used_coach": used_coach,
        "did_workout": did_workout,
        "meals_total": meals_total,
        "meal_today": today.isoformat() in meal_days,
        "first_meal_today": (meals_total >= 1 and meal_days == {today.isoformat()}),
        "first_coach_today": (used_coach and coach_first and str(coach_first["d"]) == today.isoformat()),
        "checkin_today": today.isoformat() in checkin_days,
        "has_workout_plan": has_plan,
        "workout_today": wk_today,
        "streak": streak,
        "days_inactive": days_inactive,
        "reengage_tier": tier,
        "reengage_episode": (prev_active or last_active or ""),
        "dominant_behavior": dominant,
        "active_today": active_today,
        "return_gap": return_gap,
        "trial_days_left": trial_days_left,
        "achievements_today": [r["key"] for r in ach_today],
    }


def _get(row, key, default=None):
    if row is None:
        return default
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


# ---------------------------------------------------------------------------
# Trigger catalog. kind 'slot' fires in a local-time window; 'event' fires
# whenever its condition holds (outside quiet hours). Ordered by priority.
# ---------------------------------------------------------------------------
def _iso_week(d: datetime.date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}W{w:02d}"


_SLOT_WINDOW_H = 3  # a slot stays "due" for this many hours (dedup prevents repeats)

# Decision-engine PRIORITY bands (lower = more important), per the spec:
#  1 account/subscription info · 2 user-requested reminders · 3 onboarding/activation
#  4 inactivity re-engagement · 5 positive reinforcement · 6 feature discovery/marketing
P_SUBSCRIPTION = 1
P_REMINDER     = 2
P_ACTIVATION   = 3
P_INACTIVITY   = 4
P_REINFORCE    = 5
P_DISCOVERY    = 6


# A behavior-flavored re-engagement line ALSO belongs to that behavior's category, so
# it is only ever sent when the matching toggle is on: a meal-flavored "we miss you"
# counts as a Meal Reminder, a workout-flavored one as a Workout Reminder, etc. When
# the matching toggle is OFF (or at the 14-day tier), we fall back to a neutral
# motivational line under Daily Motivation — so Daily Motivation never carries
# meal/workout/coach content, and the other toggles never leak motivational copy.
_REENGAGE_FLAVOR = {
    "workout": ("reengage_workout", "workout_reminders", "workout"),
    "meal":    ("reengage_meal",    "meal_tracking",     "scan"),
    "coach":   ("reengage_coach",   "coach_checkin",     "coach"),
    "scan":    ("reengage_scan",    "feature_discovery", "scan"),
}
_REENGAGE_TIER_COPY = {"24h": "reengage_24h", "3d": "reengage_3d",
                       "7d": "reengage_7d", "14d": "reengage_14d"}


def _reengage_resolve(s: dict, prefs: dict) -> dict:
    """Resolve re-engagement to (category, copy, link) honoring the user's toggles.
    Behavior-flavored copy is used ONLY when that behavior's own category is enabled;
    otherwise a neutral Daily-Motivation line. The 14-day tier is always neutral."""
    tier = s.get("reengage_tier")
    flavor = _REENGAGE_FLAVOR.get(s.get("dominant_behavior"))
    if tier != "14d" and flavor and pushprefs.category_enabled(prefs, flavor[1]):
        copy_key, cat, link = flavor
        return {"category": cat, "copy": copy_key, "link": link}
    return {"category": "daily_motivation",
            "copy": _REENGAGE_TIER_COPY.get(tier, "reengage_7d"), "link": "checkin"}


# Each trigger: key, category, link, kind, priority, (hour,minute) for slots,
# relevant(sig,dt), period(sig,dt) -> dedup suffix, copy key, optional ctx(sig) ->
# format dict. A trigger may instead carry resolve(sig,prefs) -> {category,copy,link}
# to pick its category/copy/link per-user (used by re-engagement so flavored content
# is gated by the toggle that matches it).
TRIGGERS = [
    # ---- (1) account / subscription information -------------------------------
    {"key": "trial_ending", "category": "subscription_retention", "link": "premium", "kind": "event",
     "priority": P_SUBSCRIPTION, "essential": True,  # time-critical → exempt from the marketing cap (#10)
     "relevant": lambda s, dt: (s["is_trial"] and s["trial_days_left"] is not None
                                and 0 <= s["trial_days_left"] <= 1),
     "period": lambda s, dt: f"trialend:{dt.date().isoformat()}", "copy": "trial_ending"},

    {"key": "sub_new_subscriber", "category": "subscription_retention", "link": "coach", "kind": "event",
     "priority": P_SUBSCRIPTION,
     "relevant": lambda s, dt: (s["premium"] and s["subscriber_age_days"] is not None and s["subscriber_age_days"] <= 1),
     "period": lambda s, dt: "once", "copy": "sub_new_subscriber"},

    # ---- (2) user-requested reminders (time-slot) -----------------------------
    # MEAL REMINDERS — breakfast / lunch / dinner. Each fires only when the user is
    # onboarded and has NOT logged a meal today; logging any meal suppresses the rest
    # of the day's meal nudges (never nudge an action already done). Category:
    # meal_tracking → gated solely by the Meal Reminders toggle.
    {"key": "meal_breakfast", "category": "meal_tracking", "link": "scan", "kind": "slot",
     "priority": P_REMINDER, "at": (config.PUSH_TIME_BREAKFAST, 30),
     "relevant": lambda s, dt: (s["onboarded"] and not s["meal_today"]),
     "period": lambda s, dt: dt.date().isoformat(), "copy": "meal_breakfast"},

    {"key": "meal_midday", "category": "meal_tracking", "link": "scan", "kind": "slot",
     "priority": P_REMINDER, "at": (config.PUSH_TIME_MIDDAY, 30),
     "relevant": lambda s, dt: (s["onboarded"] and not s["meal_today"]),
     "period": lambda s, dt: dt.date().isoformat(), "copy": "meal_midday"},

    {"key": "meal_dinner", "category": "meal_tracking", "link": "scan", "kind": "slot",
     "priority": P_REMINDER, "at": (config.PUSH_TIME_DINNER, 30),
     "relevant": lambda s, dt: (s["onboarded"] and not s["meal_today"]),
     "period": lambda s, dt: dt.date().isoformat(), "copy": "meal_dinner"},

    {"key": "meal_evening", "category": "meal_tracking", "link": "checkin", "kind": "slot",
     "priority": P_REMINDER, "at": (config.PUSH_TIME_CHECKIN, 30),
     "relevant": lambda s, dt: (s["onboarded"] and not s["meal_today"] and not s["checkin_today"]),
     "period": lambda s, dt: dt.date().isoformat(), "copy": "meal_evening"},

    # HYDRATION — up to three gentle, evenly spaced water reminders in waking hours.
    # Time-based only (the app has no water log), always suppressed by quiet hours and
    # the Hydration toggle. Category: hydration (non-marketing → not rate-capped).
    {"key": "hydration_am", "category": "hydration", "link": "checkin", "kind": "slot",
     "priority": P_REMINDER, "at": (config.PUSH_TIME_HYDRATE_1, 0),
     "relevant": lambda s, dt: s["onboarded"],
     "period": lambda s, dt: f"h1:{dt.date().isoformat()}", "copy": "hydration"},

    {"key": "hydration_noon", "category": "hydration", "link": "checkin", "kind": "slot",
     "priority": P_REMINDER, "at": (config.PUSH_TIME_HYDRATE_2, 0),
     "relevant": lambda s, dt: s["onboarded"],
     "period": lambda s, dt: f"h2:{dt.date().isoformat()}", "copy": "hydration"},

    {"key": "hydration_pm", "category": "hydration", "link": "checkin", "kind": "slot",
     "priority": P_REMINDER, "at": (config.PUSH_TIME_HYDRATE_3, 0),
     "relevant": lambda s, dt: s["onboarded"],
     "period": lambda s, dt: f"h3:{dt.date().isoformat()}", "copy": "hydration"},

    {"key": "workout_reminder", "category": "workout_reminders", "link": "workout", "kind": "slot",
     "priority": P_REMINDER, "at": (config.PUSH_TIME_EVENING, 30),
     "relevant": lambda s, dt: (s["has_workout_plan"] and not s["workout_today"]),
     "period": lambda s, dt: dt.date().isoformat(), "copy": "workout_reminder"},

    # AI COACH — a weekly check-in nudge for premium members. Category: coach_checkin
    # → gated solely by the AI Coach toggle.
    {"key": "coach_checkin", "category": "coach_checkin", "link": "coach", "kind": "slot",
     "priority": P_REMINDER, "at": (config.PUSH_TIME_COACH, 0),
     "relevant": lambda s, dt: (s["onboarded"] and s["premium"] and not s["first_coach_today"]),
     "period": lambda s, dt: _iso_week(dt.date()), "copy": "coach_checkin"},

    # ---- (3) onboarding & new-user activation ---------------------------------
    {"key": "welcome", "category": "feature_discovery", "link": "home", "kind": "event",
     "priority": P_ACTIVATION,
     "relevant": lambda s, dt: (s["account_age_days"] is not None and s["account_age_days"] <= 1),
     "period": lambda s, dt: "once", "copy": "welcome"},

    {"key": "incomplete_onboarding", "category": "feature_discovery", "link": "onboarding", "kind": "event",
     "priority": P_ACTIVATION,
     "relevant": lambda s, dt: (not s["onboarded"] and (s["account_age_days"] or 0) >= 1),
     "period": lambda s, dt: dt.date().isoformat(), "copy": "incomplete_onboarding"},

    {"key": "activate_first_meal", "category": "meal_tracking", "link": "scan", "kind": "event",
     "priority": P_ACTIVATION,
     "relevant": lambda s, dt: (s["onboarded"] and s["meals_total"] == 0 and (s["account_age_days"] or 0) >= 1),
     "period": lambda s, dt: _iso_week(dt.date()), "copy": "activate_first_meal"},

    {"key": "activate_workout_plan", "category": "feature_discovery", "link": "plan", "kind": "event",
     "priority": P_ACTIVATION,
     "relevant": lambda s, dt: (s["onboarded"] and not s["has_workout_plan"] and (s["account_age_days"] or 0) >= 2),
     "period": lambda s, dt: _iso_week(dt.date()), "copy": "discover_plan"},

    # ---- (4) inactivity re-engagement (one personalized message per tier) -----
    # Re-engagement: category + copy + link are resolved per-user via _reengage_resolve
    # so flavored content is gated by the matching toggle (see that function).
    {"key": "reengage", "category": "daily_motivation", "kind": "event",
     "priority": P_INACTIVITY,
     "relevant": lambda s, dt: s["reengage_tier"] is not None,
     "period": lambda s, dt: f"{s['reengage_tier']}:{s['reengage_episode']}",
     "resolve": _reengage_resolve},

    {"key": "sub_inactive", "category": "subscription_retention", "link": "home", "kind": "event",
     "priority": P_INACTIVITY,
     "relevant": lambda s, dt: (s["premium"] and not s["canceled"] and (s["days_inactive"] or 0) >= 7),
     "period": lambda s, dt: _iso_week(dt.date()), "copy": "sub_inactive"},

    # ---- (5) positive reinforcement -------------------------------------------
    {"key": "welcome_back", "category": "streaks_achievements", "link": "home", "kind": "event",
     "priority": P_REINFORCE,
     "relevant": lambda s, dt: (s["active_today"] and (s["return_gap"] or 0) >= 3),
     "period": lambda s, dt: f"back:{dt.date().isoformat()}", "copy": "welcome_back"},

    {"key": "workout_completed", "category": "streaks_achievements", "link": "journey", "kind": "event",
     "priority": P_REINFORCE,
     "relevant": lambda s, dt: s["workout_today"],
     "period": lambda s, dt: dt.date().isoformat(), "copy": "workout_completed"},

    {"key": "first_meal", "category": "streaks_achievements", "link": "journey", "kind": "event",
     "priority": P_REINFORCE,
     "relevant": lambda s, dt: s["first_meal_today"],
     "period": lambda s, dt: "once", "copy": "first_meal"},

    {"key": "first_coach", "category": "streaks_achievements", "link": "coach", "kind": "event",
     "priority": P_REINFORCE,
     "relevant": lambda s, dt: bool(s["first_coach_today"]),
     "period": lambda s, dt: "once", "copy": "first_coach"},

    {"key": "streak_milestone", "category": "streaks_achievements", "link": "journey", "kind": "event",
     "priority": P_REINFORCE,
     "relevant": lambda s, dt: s["streak"] in (3, 7, 14, 30, 60, 100),
     "period": lambda s, dt: f"m{s['streak']}", "copy": "streak_milestone",
     "ctx": lambda s: {"n": s["streak"]}},

    {"key": "achievement", "category": "streaks_achievements", "link": "journey", "kind": "event",
     "priority": P_REINFORCE,
     "relevant": lambda s, dt: bool(s["achievements_today"]),
     "period": lambda s, dt: "ach:" + ",".join(sorted(s["achievements_today"])), "copy": "achievement"},

    # ---- (6) feature discovery & marketing ------------------------------------
    {"key": "daily_motivation", "category": "daily_motivation", "link": "home", "kind": "slot",
     "priority": P_DISCOVERY, "at": (config.PUSH_TIME_MORNING, 0),
     "relevant": lambda s, dt: True,
     "period": lambda s, dt: dt.date().isoformat(), "copy": "daily_motivation"},

    {"key": "discover_scan", "category": "feature_discovery", "link": "scan", "kind": "event",
     "priority": P_DISCOVERY,
     "relevant": lambda s, dt: (not s["used_scan"] and (s["account_age_days"] or 0) >= 1 and s["onboarded"]),
     "period": lambda s, dt: _iso_week(dt.date()), "copy": "discover_scan"},

    {"key": "discover_coach", "category": "coach_checkin", "link": "coach", "kind": "event",
     "priority": P_DISCOVERY,
     "relevant": lambda s, dt: (not s["used_coach"] and (s["account_age_days"] or 0) >= 2 and s["onboarded"]),
     "period": lambda s, dt: _iso_week(dt.date()), "copy": "discover_coach"},

    {"key": "sub_premium_unused", "category": "subscription_retention", "link": "coach", "kind": "event",
     "priority": P_DISCOVERY,
     "relevant": lambda s, dt: (s["premium"] and not s["canceled"] and (s["account_age_days"] or 0) >= 2
                                and not s["used_coach"] and not s["used_scan"]),
     "period": lambda s, dt: _iso_week(dt.date()), "copy": "sub_premium_unused"},

    {"key": "sub_trial", "category": "subscription_retention", "link": "scan", "kind": "event",
     "priority": P_DISCOVERY,
     "relevant": lambda s, dt: (s["is_trial"] and not (s["used_scan"] and s["used_coach"])),
     "period": lambda s, dt: _iso_week(dt.date()), "copy": "sub_trial"},
]


def _slot_due(trig: dict, local_dt: datetime.datetime) -> bool:
    """True if the current local time is within the slot's [at, at+window) window."""
    h, m = trig["at"]
    slot = local_dt.replace(hour=h % 24, minute=m % 60, second=0, microsecond=0)
    end = slot + datetime.timedelta(hours=_SLOT_WINDOW_H)
    return slot <= local_dt < end


# ---------------------------------------------------------------------------
# Evaluation + send
# ---------------------------------------------------------------------------
def _tokens_for_user_env(user_id: int) -> list[str]:
    """This user's device tokens in the CURRENT APNs environment only."""
    env = "sandbox" if config.APNS_USE_SANDBOX else "production"
    with db.cursor() as c:
        rows = c.execute("SELECT token FROM device_tokens WHERE user_id=? AND environment=?",
                         (user_id, env)).fetchall()
    return [r["token"] for r in rows]


def _marketing_sent_last_day(user_id: int) -> int:
    marks = ",".join("?" * len(pushprefs.MARKETING_CATEGORIES))
    with db.cursor() as c:
        row = c.execute(
            f"SELECT COUNT(*) n FROM push_history WHERE user_id=? AND status='sent' "
            f"AND category IN ({marks}) AND created_at >= datetime('now','-1 day')",
            (user_id, *sorted(pushprefs.MARKETING_CATEGORIES))).fetchone()
    return int(row["n"] if row else 0)


def _marketing_cap_for(user_id: int) -> int:
    """ADAPTIVE: reduce the marketing cap for users who consistently ignore pushes.
    Looks at recent (14-day) marketing sends vs opens:
      • >=10 sent, 0 opened  → pause marketing (0/day)
      • >=6  sent, 0 opened  → throttle to 1/day
      • otherwise            → the configured cap
    Opening anything resets them to the normal cap."""
    base = config.PUSH_MAX_MARKETING_PER_DAY
    # Allowlisted test accounts keep the BASE cap and are never adaptively throttled —
    # otherwise a staged rollout's own (unopened) test sends would collapse the cap to 0.
    if user_id in config.PUSH_TEST_USER_IDS:
        return base
    marks = ",".join("?" * len(pushprefs.MARKETING_CATEGORIES))
    with db.cursor() as c:
        row = c.execute(
            f"SELECT COUNT(*) n, SUM(CASE WHEN opened_at IS NOT NULL THEN 1 ELSE 0 END) opened "
            f"FROM push_history WHERE user_id=? AND status='sent' AND category IN ({marks}) "
            f"AND created_at >= datetime('now','-14 day')",
            (user_id, *sorted(pushprefs.MARKETING_CATEGORIES))).fetchone()
    sent = int(row["n"] or 0) if row else 0
    opened = int(row["opened"] or 0) if row else 0
    if opened == 0:
        if sent >= 10:
            return 0
        if sent >= 6:
            return 1
    return base


# --- GLOBAL anti-spam throttle (all categories) ----------------------------------
# Counts only REAL scheduled sends — manual test ('test:%') and debug ('dbg:%') sends
# are excluded, so they neither consume the budget nor let real sends bypass it.
_NOT_TEST = "dedup_key NOT LIKE 'test:%' AND dedup_key NOT LIKE 'dbg:%'"


def _real_sends_last_day(user_id: int) -> int:
    with db.cursor() as c:
        row = c.execute(
            f"SELECT COUNT(*) n FROM push_history WHERE user_id=? AND status='sent' "
            f"AND {_NOT_TEST} AND created_at >= datetime('now','-1 day')", (user_id,)).fetchone()
    return int(row["n"] or 0) if row else 0


def _minutes_since_last_real_send(user_id: int):
    """Minutes since the user's most recent REAL scheduled push, or None if never."""
    with db.cursor() as c:
        row = c.execute(
            f"SELECT (julianday('now') - julianday(MAX(COALESCE(sent_at, created_at)))) * 1440.0 m "
            f"FROM push_history WHERE user_id=? AND status='sent' AND {_NOT_TEST}",
            (user_id,)).fetchone()
    return float(row["m"]) if row and row["m"] is not None else None


def _apply_global_throttle(user_id: int, due: list[dict]) -> list[dict]:
    """Enforce the global per-user limits across ALL categories: at most one
    non-essential notification per tick, honoring the daily cap and the minimum gap
    between sends. `due` is already priority-ordered, so the most relevant survives.
    Essential (time-critical) notices are exempt and always kept."""
    essential = [d for d in due if d["trigger"].get("essential")]
    rest = [d for d in due if not d["trigger"].get("essential")]
    sent_today = _real_sends_last_day(user_id)
    mins = _minutes_since_last_real_send(user_id)
    gap_ok = (mins is None) or (mins >= config.PUSH_MIN_GAP_MINUTES)
    allowed = 1 if (sent_today < config.PUSH_MAX_PER_DAY and gap_ok) else 0
    return essential + rest[:allowed]


def _key_seed(copy_key: str) -> int:
    """A stable per-message offset so different categories (and days) don't all land on
    the same title/body variant — fixes 'every notification opens the same way'."""
    return sum(ord(ch) for ch in (copy_key or "")) * 7


def mark_opened(user_id: int, dedup_key: str) -> bool:
    """Record a notification tap (open tracking + adaptive frequency). Idempotent."""
    if not user_id or not dedup_key:
        return False
    with db.cursor() as c:
        cur = c.execute(
            "UPDATE push_history SET opened_at=datetime('now') "
            "WHERE user_id=? AND dedup_key=? AND opened_at IS NULL",
            (user_id, dedup_key))
        return cur.rowcount > 0


def _already_handled(user_id: int, dedup_key: str) -> bool:
    with db.cursor() as c:
        return c.execute("SELECT 1 FROM push_history WHERE user_id=? AND dedup_key=?",
                         (user_id, dedup_key)).fetchone() is not None


def _claim(user_id: int, trig: dict, dedup_key: str, msg: dict, link: str | None = None,
           category: str | None = None) -> bool:
    """Reserve the unique slot BEFORE sending (idempotency). True if we got it.
    `category` overrides trig['category'] for triggers whose category is resolved
    per-user (re-engagement), so push_history records the real delivered category."""
    with db.cursor() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO push_history "
            "(user_id, category, trigger_key, dedup_key, title, body, deep_link, status) "
            "VALUES (?,?,?,?,?,?,?, 'queued')",
            (user_id, category or trig["category"], trig["key"], dedup_key,
             msg["title"], msg["body"], link if link is not None else trig.get("link")))
        return cur.rowcount == 1


def _finalize(user_id: int, dedup_key: str, status: str, attempted: int, delivered: int, detail: str = ""):
    with db.cursor() as c:
        c.execute(
            "UPDATE push_history SET status=?, attempted=?, delivered=?, detail=?, "
            "sent_at=datetime('now') WHERE user_id=? AND dedup_key=?",
            (status, attempted, delivered, detail[:200], user_id, dedup_key))


# ---------------------------------------------------------------------------
# AUTOMATIC tone rotation (there is NO user-facing tone choice). Active users cycle
# 2 Sweet : 1 Sassy; highly-engaged users get a more playful Sweet/Sassy/Sassy mix.
# Inactive users are ALWAYS Sweet (forced in evaluate_user). Roast copy is retained
# in the library but is NEVER auto-scheduled, so re-engagement can never sound mean.
# The position advances only after a SUCCESSFUL delivery (in send_due), so the cadence
# survives restarts and never resets on app open.
# ---------------------------------------------------------------------------
_ROTATION_NORMAL = ("sweet", "sweet", "sassy")
_ROTATION_ENGAGED = ("sweet", "sassy", "sassy")


def _engaged(sig: dict) -> bool:
    """Highly engaged = meaningfully active today AND a real habit signal."""
    return bool(sig.get("active_today") and (
        (sig.get("streak") or 0) >= 3 or (sig.get("meals_total") or 0) > 0
        or sig.get("did_workout") or sig.get("used_coach")))


def _rotation_cycle(sig: dict):
    return _ROTATION_ENGAGED if _engaged(sig) else _ROTATION_NORMAL


def _rotation_pos(user_id: int) -> int:
    with db.cursor() as c:
        row = c.execute("SELECT pos FROM push_rotation WHERE user_id=?", (user_id,)).fetchone()
    return int(row["pos"]) if row else 0


def rotation_tone(user_id: int, sig: dict) -> str:
    """Tone for this user's CURRENT rotation position (read-only — no advance)."""
    cycle = _rotation_cycle(sig)
    return cycle[_rotation_pos(user_id) % len(cycle)]


def advance_rotation(user_id: int, tone_used: str) -> None:
    """Advance the rotation AFTER a successful delivery. Idempotent upsert; a failed
    delivery never calls this, so it can't consume the next tone."""
    with db.cursor() as c:
        c.execute(
            "INSERT INTO push_rotation (user_id, pos, last_tone, updated_at) "
            "VALUES (?, 1, ?, datetime('now')) "
            "ON CONFLICT(user_id) DO UPDATE SET pos=pos+1, last_tone=excluded.last_tone, "
            "updated_at=datetime('now')",
            (user_id, tone_used))


def evaluate_user(user_id: int, row=None, now_local: datetime.datetime | None = None,
                  prefs: dict | None = None, sig: dict | None = None,
                  force_slots: bool = False, ignore_cap: bool = False,
                  ignore_dedup: bool = False) -> list[dict]:
    """Return the list of DUE notifications for a user (gated by prefs, quiet hours,
    time window, dedup and the marketing cap). Does NOT send — pure/testable.

    `sig` lets a caller INJECT a synthetic signals dict (debug/test harness) so an
    inactivity scenario can be evaluated without mutating real data; `force_slots`
    treats time-slot triggers as due regardless of the clock (for on-demand testing)."""
    prefs = prefs if prefs is not None else pushprefs.get(user_id)
    now_local = now_local or pushprefs.local_now(prefs)
    if not prefs.get("master", 1):
        return []
    if pushprefs.in_quiet_hours(prefs, now_local):
        return []
    sig = sig if sig is not None else signals(user_id, row)
    rot_tone = rotation_tone(user_id, sig)   # AUTOMATIC personality for active users
    inactive = sig.get("reengage_tier") is not None
    marketing_used = _marketing_sent_last_day(user_id)
    marketing_cap = _marketing_cap_for(user_id)   # ADAPTIVE (ignorers get fewer)
    seed = (now_local.timetuple().tm_yday + user_id)
    due = []
    # Decision engine: evaluate in PRIORITY order so, when a cap bites, the most
    # relevant notification wins (subscription > reminders > activation >
    # inactivity > reinforcement > discovery/marketing).
    for trig in sorted(TRIGGERS, key=lambda t: t.get("priority", 99)):
        # Resolve category/copy/link first (re-engagement picks these per-user), then
        # gate on the RESOLVED category so content never escapes its matching toggle.
        resolved = trig["resolve"](sig, prefs) if "resolve" in trig else None
        cat = resolved["category"] if resolved else trig["category"]
        if not pushprefs.category_enabled(prefs, cat):
            continue
        if trig["kind"] == "slot" and not force_slots and not _slot_due(trig, now_local):
            continue
        try:
            if not trig["relevant"](sig, now_local):
                continue
        except Exception:  # noqa: BLE001 — a bad signal never crashes the tick
            continue
        # Essential, time-critical notices (e.g. trial ending) are kept SEPARATE from
        # the marketing cap (#10): they neither consume nor are blocked by it. They
        # still respect the category toggle, quiet hours and dedup.
        is_marketing = (cat in pushprefs.MARKETING_CATEGORIES) and not trig.get("essential")
        if (not ignore_cap) and is_marketing and \
                (marketing_used + sum(1 for d in due if d["marketing"])) >= marketing_cap:
            continue
        link = resolved["link"] if resolved else (trig.get("link"))
        copy_key = resolved["copy"] if resolved else trig["copy"]
        dedup_key = f"{trig['key']}:{trig['period'](sig, now_local)}"
        if (not ignore_dedup) and _already_handled(user_id, dedup_key):
            continue
        ctx = trig.get("ctx", lambda s: {})(sig)
        ctx.setdefault("name", sig.get("name", ""))
        # Inactive users, essential notices, and the 14-day tier are ALWAYS Sweet
        # (supportive, never sarcastic). Everyone else follows the automatic rotation.
        forced_sweet = inactive or trig.get("essential") or copy_key == "reengage_14d"
        msg_tone = "sweet" if forced_sweet else rot_tone
        # Per-message seed varies by trigger + day so openers/variants differ across
        # categories; category label selects a relevant opener for sassy/roast.
        label = _REPORT_CATEGORY.get(trig["key"], cat)
        msg = pushcopy.pick(copy_key, tone=msg_tone, seed=seed + _key_seed(copy_key),
                            ctx=ctx, category=label)
        if not msg:
            continue
        due.append({"trigger": trig, "dedup_key": dedup_key, "msg": msg,
                    "category": cat, "link": link, "marketing": is_marketing,
                    "priority": trig.get("priority", 99),
                    "tone": msg_tone, "rotation": (not forced_sweet)})
    return due


def send_due(user_id: int, due: list[dict], max_per_user: int = 3) -> int:
    """Claim + send each due notification. Returns the number actually sent."""
    import push
    sent = 0
    for item in due:
        if sent >= max_per_user:
            break
        if not _claim(user_id, item["trigger"], item["dedup_key"], item["msg"],
                      link=item["link"], category=item["category"]):
            continue  # someone else claimed it (restart/concurrent) — never double-send
        tokens = _tokens_for_user_env(user_id)
        if not tokens:
            _finalize(user_id, item["dedup_key"], "skipped", 0, 0, "no device tokens")
            continue
        # Include the dedup_key ("d") so the app can report an OPEN back to us on tap.
        res = push.send_to_tokens(
            tokens, item["msg"]["title"], item["msg"]["body"],
            payload_extra={"link": item["link"], "category": item["category"],
                           "d": item["dedup_key"]},
            collapse_id=item["trigger"]["key"])
        delivered = int(res.get("delivered", 0))
        status = "sent" if delivered > 0 else "failed"
        _finalize(user_id, item["dedup_key"], status, int(res.get("attempted", 0)), delivered,
                  f"configured={res.get('configured')} detail={res.get('detail','')}")
        if delivered > 0:
            sent += 1
            # Advance the tone rotation ONLY on a successful rotation delivery, so a
            # failed send never consumes the next tone (sweet-forced sends don't rotate).
            if item.get("rotation"):
                advance_rotation(user_id, item.get("tone", "sweet"))
    return sent


# Trigger key -> the user-facing category label it rolls up to (for reporting).
_REPORT_CATEGORY = {
    "meal_breakfast": "Meal", "meal_midday": "Meal", "meal_dinner": "Meal",
    "meal_evening": "Meal", "activate_first_meal": "Meal", "first_meal": "Meal",
    "hydration_am": "Hydration", "hydration_noon": "Hydration", "hydration_pm": "Hydration",
    "workout_reminder": "Workout", "workout_completed": "Workout", "activate_workout_plan": "Workout",
    "coach_checkin": "AI Coach", "discover_coach": "AI Coach", "first_coach": "AI Coach",
    "daily_motivation": "Daily Motivation", "reengage": "Re-engagement",
    "streak_milestone": "Streaks", "achievement": "Streaks", "welcome_back": "Streaks",
    "discover_scan": "Feature Discovery", "welcome": "Feature Discovery",
    "incomplete_onboarding": "Feature Discovery",
    "trial_ending": "Subscription", "sub_new_subscriber": "Subscription",
    "sub_trial": "Subscription", "sub_premium_unused": "Subscription", "sub_inactive": "Subscription",
}


def evaluate_explain(user_id: int, now_local: datetime.datetime | None = None) -> dict:
    """READ-ONLY diagnostic: run the real decision gates for a user and report, per
    trigger, whether it is ELIGIBLE or SKIPPED and exactly why. Sends nothing, mutates
    nothing. Mirrors evaluate_user's gate order so 'no category is silently disabled'
    and 'no duplicates' are directly verifiable in production."""
    prefs = pushprefs.get(user_id)
    now_local = now_local or pushprefs.local_now(prefs)
    sig = signals(user_id)
    master = bool(prefs.get("master", 1))
    quiet = pushprefs.in_quiet_hours(prefs, now_local)
    rot = rotation_tone(user_id, sig)
    inactive = sig.get("reengage_tier") is not None
    mkt_used = _marketing_sent_last_day(user_id)
    mkt_cap = _marketing_cap_for(user_id)
    rows, mkt_pending = [], 0
    for trig in sorted(TRIGGERS, key=lambda t: t.get("priority", 99)):
        resolved = trig["resolve"](sig, prefs) if "resolve" in trig else None
        cat = resolved["category"] if resolved else trig["category"]
        key = trig["key"]
        label = _REPORT_CATEGORY.get(key, cat)
        status, reason = "eligible", ""
        if not master:
            status, reason = "skipped", "master switch OFF"
        elif quiet:
            status, reason = "skipped", "quiet hours"
        elif not pushprefs.category_enabled(prefs, cat):
            status, reason = "skipped", f"category '{cat}' turned off"
        elif trig["kind"] == "slot" and not _slot_due(trig, now_local):
            h, m = trig["at"]
            status, reason = "skipped", f"outside time window ({h:02d}:{m:02d} +{_SLOT_WINDOW_H}h)"
        else:
            try:
                rel = bool(trig["relevant"](sig, now_local))
            except Exception:  # noqa: BLE001
                rel = False
            if not rel:
                status, reason = "skipped", "condition not met for this user right now"
            else:
                is_mkt = (cat in pushprefs.MARKETING_CATEGORIES) and not trig.get("essential")
                dedup = f"{key}:{trig['period'](sig, now_local)}"
                if is_mkt and (mkt_used + mkt_pending) >= mkt_cap:
                    status, reason = "skipped", f"marketing cap reached ({mkt_cap}/day)"
                elif _already_handled(user_id, dedup):
                    status, reason = "skipped", "already sent this period (dedup)"
                else:
                    reason = "would deliver on the next scheduler tick"
                    if is_mkt:
                        mkt_pending += 1
        rows.append({"category": label, "trigger": key, "status": status, "reason": reason})
    eligible = [r for r in rows if r["status"] == "eligible"]
    sent_today = _real_sends_last_day(user_id)
    mins = _minutes_since_last_real_send(user_id)
    gap_ok = (mins is None) or (mins >= config.PUSH_MIN_GAP_MINUTES)
    more_allowed_now = (sent_today < config.PUSH_MAX_PER_DAY) and gap_ok
    return {
        "user_id": user_id, "now_local": now_local.strftime("%Y-%m-%d %H:%M %Z"),
        "master": master, "in_quiet_hours": quiet, "rotation_tone_now": rot,
        "inactive_tier": sig.get("reengage_tier"), "marketing_used_today": mkt_used,
        "marketing_cap": mkt_cap, "eligible_count": len(eligible),
        "eligible": [r["category"] + "/" + r["trigger"] for r in eligible],
        # GLOBAL anti-spam state: even when several are 'eligible', at most ONE
        # non-essential actually sends per tick, ≤ PUSH_MAX_PER_DAY/day, ≥ gap apart.
        "global_limits": {
            "sent_today": sent_today, "daily_cap": config.PUSH_MAX_PER_DAY,
            "min_gap_minutes": config.PUSH_MIN_GAP_MINUTES,
            "minutes_since_last_send": (round(mins) if mins is not None else None),
            "another_push_allowed_right_now": more_allowed_now,
        },
        "triggers": rows,
    }


def _candidate_user_ids() -> list[int]:
    """Users with at least one device token in the current environment. Restricted to
    PUSH_TEST_USER_IDS when that safety list is set."""
    env = "sandbox" if config.APNS_USE_SANDBOX else "production"
    with db.cursor() as c:
        rows = c.execute(
            "SELECT DISTINCT user_id FROM device_tokens WHERE user_id IS NOT NULL AND environment=?",
            (env,)).fetchall()
    ids = [int(r["user_id"]) for r in rows]
    if config.PUSH_TEST_USER_IDS:
        ids = [i for i in ids if i in config.PUSH_TEST_USER_IDS]
    return ids


def process_all(max_total: int | None = None) -> dict:
    """Evaluate all candidate users and send due notifications. Returns a summary."""
    max_total = max_total if max_total is not None else config.PUSH_MAX_PER_TICK
    summary = {"users": 0, "sent": 0, "skipped_users": 0}
    budget = max_total
    for uid in _candidate_user_ids():
        if budget <= 0:
            break
        summary["users"] += 1
        try:
            with db.cursor() as c:
                row = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not row or not _get(row, "active", 1):
                summary["skipped_users"] += 1
                continue
            eligible = evaluate_user(uid, row=row)
            # GLOBAL anti-spam: across ALL categories, at most one non-essential push per
            # tick, honoring the daily cap + minimum gap (essential exempt). This is what
            # prevents the every-15-minutes behavior when several categories are eligible.
            due = _apply_global_throttle(uid, eligible)
            # Staged rollout: when a test-user allowlist is set, log the per-category
            # breakdown (eligible vs actually queued) so execution is auditable.
            if config.PUSH_TEST_USER_IDS:
                elig_cats = sorted({_REPORT_CATEGORY.get(d["trigger"]["key"], d["category"]) for d in eligible})
                queued_cats = sorted({_REPORT_CATEGORY.get(d["trigger"]["key"], d["category"]) for d in due})
                print(f"[caloria][push] eval user={uid} eligible={len(eligible)}{elig_cats or '[]'} "
                      f"-> queued_after_throttle={queued_cats or '[]'}")
            n = send_due(uid, due, max_per_user=min(3, budget))
            summary["sent"] += n
            budget -= n
        except Exception as e:  # noqa: BLE001 — one user's failure never stops the tick
            print(f"[caloria][push] user {uid} eval error: {e}")
    return summary


def send_test(user_id: int, category: str | None = None) -> dict:
    """Send ONE sample notification to the CALLER'S OWN devices only — for on-device
    verification. Bypasses the scheduler, the campaign gate and dedup (so it can be
    re-run), but obviously can never reach another user. Logs to push_history."""
    import push
    cat = category if category in pushprefs.CATEGORIES else "daily_motivation"
    sample_copy = {
        "daily_motivation": "daily_motivation", "meal_tracking": "meal_midday",
        "hydration": "hydration", "workout_reminders": "workout_reminder",
        "coach_checkin": "coach_checkin", "streaks_achievements": "streak_milestone",
        "feature_discovery": "discover_scan", "subscription_retention": "sub_premium_unused",
    }[cat]
    link = {"daily_motivation": "home", "meal_tracking": "scan", "hydration": "checkin",
            "workout_reminders": "workout", "coach_checkin": "coach",
            "streaks_achievements": "journey", "feature_discovery": "scan",
            "subscription_retention": "coach"}[cat]
    tone = pushprefs.get(user_id).get("tone") or config.PUSH_DEFAULT_TONE
    msg = pushcopy.pick(sample_copy, tone=tone, seed=datetime.datetime.now().microsecond,
                        ctx={"n": 7, "name": ""})
    tokens = _tokens_for_user_env(user_id)
    dedup = f"test:{cat}:{datetime.datetime.utcnow().isoformat()}"
    with db.cursor() as c:
        c.execute("INSERT OR IGNORE INTO push_history "
                  "(user_id, category, trigger_key, dedup_key, title, body, deep_link, status) "
                  "VALUES (?,?,?,?,?,?,?, 'queued')",
                  (user_id, cat, "test", dedup, msg["title"], msg["body"], link))
    env = "sandbox" if config.APNS_USE_SANDBOX else "production"
    if not tokens:
        _finalize(user_id, dedup, "skipped", 0, 0, "no device tokens")
        print(f"[caloria][push][test] user={user_id} env={env} NO TOKENS → nothing to send")
        return {"attempted": 0, "delivered": 0, "configured": __import__("apns").sendable(),
                "sent": False, "detail": "no_device_tokens",
                "note": "No device token registered for this account in the current APNs "
                        f"environment ({env}). Open the app, allow notifications, then retry."}
    res = push.send_to_tokens(tokens, msg["title"], msg["body"],
                              payload_extra={"link": link, "category": cat, "d": dedup},
                              collapse_id="test")
    delivered = int(res.get("delivered", 0))
    detail = res.get("detail", "")
    _finalize(user_id, dedup, "sent" if delivered else "failed",
              int(res.get("attempted", 0)), delivered,
              f"configured={res.get('configured')} detail={detail}")
    # Clear diagnostic log of the real APNs outcome (not a false success).
    print(f"[caloria][push][test] user={user_id} env={env} tokens={len(tokens)} "
          f"attempted={res.get('attempted')} delivered={delivered} "
          f"configured={res.get('configured')} detail='{detail}'")
    return {**res, "sent": delivered > 0, "title": msg["title"], "body": msg["body"],
            "link": link, "category": cat}


def stats(limit: int = 50) -> dict:
    """Admin delivery + engagement stats from push_history: totals, open rate,
    per-category breakdown (sent/opened/open-rate), inactivity-recovery, and recent rows.
    Reports MEASURED data only — never claims improvements."""
    with db.cursor() as c:
        totals = c.execute(
            "SELECT COUNT(*) n, "
            "SUM(CASE WHEN status='sent' THEN 1 ELSE 0 END) sent, "
            "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) failed, "
            "SUM(CASE WHEN status='skipped' THEN 1 ELSE 0 END) skipped, "
            "SUM(CASE WHEN opened_at IS NOT NULL THEN 1 ELSE 0 END) opened, "
            "SUM(attempted) attempted, SUM(delivered) delivered FROM push_history").fetchone()
        by_cat = c.execute(
            "SELECT category, "
            "SUM(CASE WHEN status='sent' THEN 1 ELSE 0 END) sent, "
            "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) failed, "
            "SUM(CASE WHEN opened_at IS NOT NULL THEN 1 ELSE 0 END) opened, "
            "COUNT(*) n FROM push_history GROUP BY category ORDER BY category").fetchall()
        # Inactivity recovery: of re-engagement pushes sent, how many were opened
        # (a measured proxy for recovery; true activity-after is computed live elsewhere).
        reng = c.execute(
            "SELECT COUNT(*) sent, SUM(CASE WHEN opened_at IS NOT NULL THEN 1 ELSE 0 END) opened "
            "FROM push_history WHERE trigger_key='reengage' AND status='sent'").fetchone()
        recent = c.execute(
            "SELECT user_id, category, trigger_key, title, status, attempted, delivered, "
            "opened_at, created_at, sent_at FROM push_history ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def rate(opened, sent):
        return round(100.0 * opened / sent, 1) if sent else None

    t = {k: (totals[k] or 0) for k in ("n", "sent", "failed", "skipped", "opened", "attempted", "delivered")} if totals else {}
    return {
        "configured": __import__("apns").sendable(),
        "campaigns_enabled": config.PUSH_CAMPAIGNS_ENABLED,
        "test_user_ids": sorted(config.PUSH_TEST_USER_IDS),
        "totals": t,
        "open_rate_pct": rate(t.get("opened", 0), t.get("sent", 0)) if t else None,
        "by_category": [{"category": r["category"], "sent": r["sent"] or 0, "failed": r["failed"] or 0,
                         "opened": r["opened"] or 0, "total": r["n"],
                         "open_rate_pct": rate(r["opened"] or 0, r["sent"] or 0)} for r in by_cat],
        "reengagement": {"sent": (reng["sent"] or 0) if reng else 0,
                         "opened": (reng["opened"] or 0) if reng else 0,
                         "recovery_rate_pct": rate((reng["opened"] or 0) if reng else 0,
                                                   (reng["sent"] or 0) if reng else 0)},
        "recent": [dict(r) for r in recent],
    }


# ---------------------------------------------------------------------------
# DEBUG / TEST HARNESS — on-device verification WITHOUT waiting or mutating data.
# Every function here targets ONLY the caller's own device tokens, bypasses the
# campaign gate + dedup (so a scenario can be re-fired), and NEVER writes to
# meals/users/subscription rows — it only synthesizes a signals dict and logs to
# the push_history dev table. The server restricts these to admin / test users.
# ---------------------------------------------------------------------------
def _trigger_by_key(key: str):
    for t in TRIGGERS:
        if t["key"] == key:
            return t
    return None


def _tier_for_days(d: int):
    if d == 1:
        return "24h"
    if 3 <= d < 7:
        return "3d"
    if 7 <= d < 14:
        return "7d"
    if d >= 14:
        return "14d"
    return None


# trigger_key -> signal overrides that make exactly that trigger relevant.
_SCENARIO_SIG = {
    "welcome":               {"account_age_days": 0, "onboarded": True},
    "incomplete_onboarding": {"onboarded": False, "account_age_days": 1},
    "activate_first_meal":   {"onboarded": True, "meals_total": 0, "account_age_days": 1},
    "activate_workout_plan": {"onboarded": True, "has_workout_plan": False, "account_age_days": 2},
    "meal_breakfast":        {"onboarded": True, "meal_today": False},
    "meal_midday":           {"onboarded": True, "meal_today": False},
    "meal_dinner":           {"onboarded": True, "meal_today": False},
    "meal_evening":          {"onboarded": True, "meal_today": False, "checkin_today": False},
    "hydration_am":          {"onboarded": True},
    "hydration_noon":        {"onboarded": True},
    "hydration_pm":          {"onboarded": True},
    "coach_checkin":         {"onboarded": True, "premium": True, "first_coach_today": False},
    "workout_reminder":      {"has_workout_plan": True, "workout_today": False},
    "workout_completed":     {"workout_today": True},
    "first_meal":            {"first_meal_today": True},
    "first_coach":           {"first_coach_today": True},
    "streak_milestone":      {"streak": 7},
    "welcome_back":          {"active_today": True, "return_gap": 7},
    "achievement":           {"achievements_today": ["streak_week"]},
    "trial_ending":          {"is_trial": True, "status": "trialing", "trial_days_left": 1},
    "sub_new_subscriber":    {"premium": True, "subscriber_age_days": 0},
    "sub_inactive":          {"premium": True, "canceled": False, "days_inactive": 8},
    "sub_premium_unused":    {"premium": True, "canceled": False, "account_age_days": 3,
                              "used_coach": False, "used_scan": False},
    "sub_trial":             {"is_trial": True, "status": "trialing", "used_scan": False, "used_coach": False},
    "discover_scan":         {"used_scan": False, "account_age_days": 1, "onboarded": True},
    "discover_coach":        {"used_coach": False, "account_age_days": 2, "onboarded": True},
    "daily_motivation":      {},
    "reengage":              {},  # driven by the `days` argument
}


def debug_scenarios() -> list:
    """Every fireable trigger key (one per notification type)."""
    return [t["key"] for t in TRIGGERS]


_dbg_counter = 0


def _debug_dispatch(user_id: int, trig: dict, msg: dict, link) -> dict:
    """Send ONE prebuilt message to the caller's own tokens with a UNIQUE collapse id
    (so test pushes STACK on the lock screen instead of replacing each other) and a
    unique dedup (so any trigger can be re-fired). Logs to push_history."""
    global _dbg_counter
    import push
    _dbg_counter += 1
    dedup = f"dbg:{trig['key']}:{datetime.datetime.utcnow().isoformat()}.{_dbg_counter}"
    with db.cursor() as c:
        c.execute("INSERT OR IGNORE INTO push_history "
                  "(user_id, category, trigger_key, dedup_key, title, body, deep_link, status) "
                  "VALUES (?,?,?,?,?,?,?, 'queued')",
                  (user_id, trig["category"], trig["key"], dedup, msg["title"], msg["body"], link))
    tokens = _tokens_for_user_env(user_id)
    if not tokens:
        _finalize(user_id, dedup, "skipped", 0, 0, "no device tokens")
        return {"delivered": 0, "attempted": 0, "title": msg["title"], "body": msg["body"],
                "link": link, "note": "no device tokens for this user in the current APNs env"}
    res = push.send_to_tokens(tokens, msg["title"], msg["body"],
                              payload_extra={"link": link, "category": trig["category"], "d": dedup},
                              collapse_id=dedup)  # UNIQUE per debug send → never replaces
    delivered = int(res.get("delivered", 0))
    _finalize(user_id, dedup, "sent" if delivered else "failed",
              int(res.get("attempted", 0)), delivered, f"configured={res.get('configured')}")
    return {"delivered": delivered, "attempted": int(res.get("attempted", 0)),
            "title": msg["title"], "body": msg["body"], "link": link,
            "configured": res.get("configured"), "dedup_key": dedup}


def _send_one(user_id: int, trig: dict, copy_key: str, link, ctx: dict, seed: int,
              tone: str | None = None) -> dict:
    """Build + send one message to the caller's own tokens; log to push_history."""
    ctx = dict(ctx or {})
    ctx.setdefault("name", "")
    tone = tone or pushprefs.get(user_id).get("tone") or config.PUSH_DEFAULT_TONE
    if copy_key == "reengage_14d":
        tone = "sweet"   # 14-day tier is always warm/neutral
    msg = pushcopy.pick(copy_key, tone=tone, seed=seed, ctx=ctx)
    if not msg:
        return {"error": f"no copy for '{copy_key}'", "delivered": 0, "attempted": 0}
    return _debug_dispatch(user_id, trig, msg, link)


# Every copy key -> (deep link, category) so ANY message can be fired standalone with
# the correct screen + logging category (for deep-link + open-tracking verification).
_COPY_META = {
    "daily_motivation":      ("home", "daily_motivation"),
    "welcome":               ("home", "feature_discovery"),
    "meal_breakfast":        ("scan", "meal_tracking"),
    "meal_midday":           ("scan", "meal_tracking"),
    "meal_dinner":           ("scan", "meal_tracking"),
    "meal_evening":          ("checkin", "meal_tracking"),
    "meal_log":              ("scan", "meal_tracking"),
    "hydration":             ("checkin", "hydration"),
    "coach_checkin":         ("coach", "coach_checkin"),
    "workout_reminder":      ("workout", "workout_reminders"),
    "workout_completed":     ("journey", "streaks_achievements"),
    "streak":                ("journey", "streaks_achievements"),
    "streak_milestone":      ("journey", "streaks_achievements"),
    "achievement":           ("journey", "streaks_achievements"),
    "discover_scan":         ("scan", "feature_discovery"),
    "discover_coach":        ("coach", "coach_checkin"),
    "discover_plan":         ("plan", "feature_discovery"),
    "incomplete_onboarding": ("onboarding", "feature_discovery"),
    "sub_new_subscriber":    ("coach", "subscription_retention"),
    "sub_trial":             ("scan", "subscription_retention"),
    "sub_premium_unused":    ("coach", "subscription_retention"),
    "sub_inactive":          ("home", "subscription_retention"),
    "reengage_24h":          ("checkin", "daily_motivation"),
    "reengage_3d":           ("checkin", "daily_motivation"),
    "reengage_7d":           ("checkin", "daily_motivation"),
    "reengage_14d":          ("checkin", "daily_motivation"),
    "reengage_workout":      ("workout", "daily_motivation"),
    "reengage_meal":         ("scan", "daily_motivation"),
    "reengage_coach":        ("coach", "daily_motivation"),
    "reengage_scan":         ("scan", "daily_motivation"),
    "first_meal":            ("journey", "streaks_achievements"),
    "first_coach":           ("coach", "streaks_achievements"),
    "welcome_back":          ("home", "streaks_achievements"),
    "activate_first_meal":   ("scan", "meal_tracking"),
    "trial_ending":          ("premium", "subscription_retention"),
}


def debug_copy_keys() -> list:
    """Every distinct notification MESSAGE key (what the user actually sees)."""
    return [k for k in _COPY_META if pushcopy.variations(k)]


def debug_fire_copy(user_id: int, copy_key: str, tone: str | None = None) -> dict:
    """Send ONE exact copy message to the caller's own device in a given TONE (preview
    any notification/tone individually), with its correct deep link. Never mutates
    data; stacks on the lock screen (unique collapse id)."""
    link, category = _COPY_META.get(copy_key, ("home", "daily_motivation"))
    tone = tone or pushprefs.get(user_id).get("tone") or config.PUSH_DEFAULT_TONE
    if copy_key == "reengage_14d":
        tone = "sweet"   # 14-day tier is always warm/neutral
    msg = pushcopy.pick(copy_key, tone=tone, seed=datetime.datetime.now().microsecond,
                        ctx={"n": 7, "name": ""})
    if not msg:
        return {"error": f"unknown copy '{copy_key}'", "available": debug_copy_keys()}
    trig = {"key": copy_key, "category": category}
    res = _debug_dispatch(user_id, trig, msg, link)
    return {"copy": copy_key, "category": category, "tone": tone,
            "sent": res.get("delivered", 0) > 0, **res}


def debug_fire(user_id: int, trigger_key: str, days=None, respect_quiet: bool = False) -> dict:
    """Fire ONE named trigger to the caller's own device NOW. Synthesizes the signals
    that make that trigger relevant; never mutates real data. Returns the relevance +
    quiet-hours state + the exact title/body/deep-link delivered."""
    trig = _trigger_by_key(trigger_key)
    if trig is None:
        return {"error": "unknown trigger", "available": debug_scenarios()}
    prefs = pushprefs.get(user_id)
    now_local = pushprefs.local_now(prefs)
    in_quiet = pushprefs.in_quiet_hours(prefs, now_local)
    sig = dict(signals(user_id))
    sig.update(_SCENARIO_SIG.get(trigger_key, {}))
    if trigger_key == "reengage":
        d = int(days if days is not None else 7)
        sig.update({"days_inactive": d, "reengage_tier": _tier_for_days(d),
                    "reengage_episode": f"dbg{d}", "active_today": False})
    try:
        relevant = bool(trig["relevant"](sig, now_local))
    except Exception:  # noqa: BLE001
        relevant = False
    out = {"trigger": trigger_key, "category": trig["category"], "relevant": relevant,
           "in_quiet_hours": in_quiet, "sent": False}
    if respect_quiet and in_quiet:
        out["note"] = "suppressed: quiet hours"
        return out
    if "resolve" in trig:
        r = trig["resolve"](sig, prefs)
        link, copy_key = r["link"], r["copy"]
        out["category"] = r["category"]
    else:
        link = trig.get("link")
        copy_key = trig["copy"]
    ctx = trig.get("ctx", lambda s: {})(sig)
    res = _send_one(user_id, trig, copy_key, link, ctx, seed=(now_local.microsecond or user_id))
    out.update(res)
    out["sent"] = res.get("delivered", 0) > 0
    return out


def debug_simulate(user_id: int, days: int, respect_quiet: bool = True) -> dict:
    """Simulate N days of inactivity (days<=0 = active today) and run the REAL decision
    engine end-to-end, sending whatever is due to the caller's own device. Proves tier
    escalation (24h/3d/7d/14d) and that becoming active STOPS re-engagement. Never
    mutates real data."""
    prefs = pushprefs.get(user_id)
    now_local = pushprefs.local_now(prefs)
    in_quiet = pushprefs.in_quiet_hours(prefs, now_local)
    sig = dict(signals(user_id))
    d = int(days)
    if d <= 0:  # user is active again → the inactivity sequence must stop
        sig.update({"days_inactive": 0, "reengage_tier": None, "active_today": True, "return_gap": 0})
    else:
        sig.update({"days_inactive": d, "reengage_tier": _tier_for_days(d),
                    "reengage_episode": f"dbg{d}:{now_local.date().isoformat()}",
                    "active_today": False, "meal_today": False, "checkin_today": False,
                    "workout_today": False})
    eval_prefs = prefs
    if not respect_quiet and in_quiet:  # neutralize the quiet gate for this evaluation only
        eval_prefs = {**prefs, "quiet_start": 0, "quiet_end": 0}
    # DEBUG: ignore the marketing cap + dedup so the tester actually SEES every due
    # notification (production process_all keeps the cap, dedup and global throttle).
    due = evaluate_user(user_id, now_local=now_local, prefs=eval_prefs, sig=sig,
                        ignore_cap=True, ignore_dedup=True)
    chosen = [{"trigger": x["trigger"]["key"], "category": x["category"], "priority": x["priority"],
               "title": x["msg"]["title"], "body": x["msg"]["body"]} for x in due]
    result = {"simulated_days_inactive": d, "reengage_tier": sig["reengage_tier"],
              "in_quiet_hours": in_quiet, "due": chosen, "sent": False, "sent_count": 0}
    if respect_quiet and in_quiet:
        result["note"] = "evaluated but NOT sent: quiet hours"
        return result
    # Dispatch each due item with a UNIQUE collapse id so they stack on the device.
    n = sum(1 for x in due if _debug_dispatch(user_id, x["trigger"], x["msg"], x["link"]).get("delivered", 0) > 0)
    result["sent_count"] = n
    result["sent"] = n > 0
    return result


def debug_reset(user_id: int) -> dict:
    """Clear the caller's OWN push_history so triggers/tiers can re-fire during testing.
    Only ever deletes rows for this one user."""
    with db.cursor() as c:
        cur = c.execute("DELETE FROM push_history WHERE user_id=?", (user_id,))
    return {"ok": True, "deleted": cur.rowcount}


def run_scheduler(interval_seconds: int | None = None):
    """Daemon loop — only auto-sends when config.push_campaigns_ready()."""
    import time
    interval = interval_seconds if interval_seconds is not None else config.PUSH_TICK_SECONDS
    while True:
        try:
            if config.push_campaigns_ready():
                result = process_all()
                # Heartbeat every tick (not only when something sent) so production
                # logs prove the scheduler is alive and evaluating.
                scope = f"test_users={sorted(config.PUSH_TEST_USER_IDS)}" if config.PUSH_TEST_USER_IDS else "ALL users"
                print(f"[caloria][push] tick ran ({scope}): {result}")
        except Exception as e:  # noqa: BLE001
            print(f"[caloria][push] scheduler error: {e}")
        time.sleep(interval)
