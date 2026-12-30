"""pushprefs.py — per-user PUSH notification preferences, timezone & quiet hours.

One row per user in push_prefs (absent row == all defaults ON). This module owns:
  • the six category toggles + master switch,
  • the user's IANA timezone (for local scheduling),
  • quiet-hours (no notification during the user's local quiet window),
  • the gate every send passes through: allowed(user_id, category, local_dt).

It stores preferences and timezone; it does not send anything. Marketing-rate
limits, dedup and targeting live in pushengine.py.
"""
from __future__ import annotations

import datetime

import config
import db

try:
    from zoneinfo import ZoneInfo  # Python 3.9+
except Exception:  # noqa: BLE001 — extremely old runtime
    ZoneInfo = None  # type: ignore

# The user-controllable categories (DB columns) + the master switch. Each maps 1:1
# to a toggle in the iOS app and gates exactly its own notifications — no category
# ever sends another category's content.
CATEGORIES = (
    "meal_tracking",          # breakfast/lunch/dinner + "log your meal" nudges
    "hydration",              # gentle water reminders through waking hours
    "workout_reminders",      # scheduled / incomplete workout nudges
    "daily_motivation",       # mindset / self-care / consistency ONLY
    "coach_checkin",          # AI Wellness Coach check-ins & recommendations
    "streaks_achievements",   # milestone & badge celebrations
    "feature_discovery",      # tips about features (never meal/workout/coach reminders)
    "subscription_retention",  # premium onboarding / trial / offers
)
# Which categories count as MARKETING for the per-day cap (see config). Functional,
# user-requested reminders (meals, hydration, workouts, coach check-ins) are NEVER
# capped as marketing — only promotional/discovery copy is.
MARKETING_CATEGORIES = {"daily_motivation", "feature_discovery", "subscription_retention"}

# Selectable notification tone (copy personality). Sassy is the default for new users.
VALID_TONES = ("sweet", "sassy", "roast")

_DEFAULTS = {
    "master": 1,
    "meal_tracking": 1,
    "hydration": 1,
    "workout_reminders": 1,
    "daily_motivation": 1,
    "coach_checkin": 1,
    "streaks_achievements": 1,
    "feature_discovery": 1,
    "subscription_retention": 1,
    "quiet_start": config.PUSH_QUIET_START,
    "quiet_end": config.PUSH_QUIET_END,
    "timezone": None,  # resolved to config.PUSH_DEFAULT_TZ when used
    "tone": config.PUSH_DEFAULT_TONE,
}


def get(user_id: int) -> dict:
    """Return the user's preferences, falling back to defaults for any missing row."""
    out = dict(_DEFAULTS)
    with db.cursor() as c:
        row = c.execute("SELECT * FROM push_prefs WHERE user_id=?", (user_id,)).fetchone()
    if row:
        for k in _DEFAULTS:
            v = row[k]
            if v is not None:
                out[k] = v
    return out


def _ensure_row(c, user_id: int) -> None:
    c.execute("INSERT OR IGNORE INTO push_prefs (user_id) VALUES (?)", (user_id,))


def set_prefs(user_id: int, changes: dict) -> dict:
    """Update any subset of {master, <category>, quiet_start, quiet_end, timezone}.
    Unknown keys are ignored. Returns the full, updated preferences."""
    allowed_bool = {"master", *CATEGORIES}
    sets, vals = [], []
    for k, v in (changes or {}).items():
        if k in allowed_bool:
            sets.append(f"{k}=?"); vals.append(1 if v else 0)
        elif k in ("quiet_start", "quiet_end"):
            try:
                h = int(v) % 24
            except (TypeError, ValueError):
                continue
            sets.append(f"{k}=?"); vals.append(h)
        elif k == "timezone":
            tz = _normalize_tz(v)
            if tz is not None:
                sets.append("timezone=?"); vals.append(tz)
        elif k == "tone":
            if v in VALID_TONES:
                sets.append("tone=?"); vals.append(v)
    if sets:
        sets.append("updated_at=datetime('now')")
        with db.cursor() as c:
            _ensure_row(c, user_id)
            c.execute(f"UPDATE push_prefs SET {', '.join(sets)} WHERE user_id=?", (*vals, user_id))
    return get(user_id)


def set_timezone(user_id: int, tz: str | None) -> None:
    """Persist the user's IANA timezone (called from device-token registration).
    No-op for an unknown/invalid tz, so a bad client value can't corrupt scheduling."""
    tz = _normalize_tz(tz)
    if tz is None or not user_id:
        return
    with db.cursor() as c:
        _ensure_row(c, user_id)
        c.execute("UPDATE push_prefs SET timezone=?, updated_at=datetime('now') WHERE user_id=?",
                  (tz, user_id))


def _normalize_tz(tz) -> str | None:
    """Validate an IANA timezone string; return it if real, else None."""
    if not tz or not isinstance(tz, str):
        return None
    tz = tz.strip()
    if not tz or len(tz) > 64:
        return None
    if ZoneInfo is None:
        return tz  # can't validate on an ancient runtime; trust it
    try:
        ZoneInfo(tz)
        return tz
    except Exception:  # noqa: BLE001 — unknown zone
        return None


def tzinfo_for(prefs: dict):
    """A tzinfo for the user's timezone (falls back to the configured default, then UTC)."""
    name = prefs.get("timezone") or config.PUSH_DEFAULT_TZ
    if ZoneInfo is None:
        return datetime.timezone.utc
    for cand in (name, config.PUSH_DEFAULT_TZ):
        try:
            return ZoneInfo(cand)
        except Exception:  # noqa: BLE001
            continue
    return datetime.timezone.utc


def local_now(prefs: dict) -> datetime.datetime:
    """Current time in the user's local timezone."""
    return datetime.datetime.now(tzinfo_for(prefs))


def in_quiet_hours(prefs: dict, local_dt: datetime.datetime) -> bool:
    """True if local_dt falls inside the user's quiet-hours window (wraps midnight)."""
    start = int(prefs.get("quiet_start", config.PUSH_QUIET_START)) % 24
    end = int(prefs.get("quiet_end", config.PUSH_QUIET_END)) % 24
    h = local_dt.hour
    if start == end:
        return False  # no quiet window
    if start < end:
        return start <= h < end
    return h >= start or h < end  # wraps midnight (e.g. 21 -> 8)


def category_enabled(prefs: dict, category: str) -> bool:
    """Master switch AND the specific category toggle must both be on."""
    if not prefs.get("master", 1):
        return False
    return bool(prefs.get(category, 1))


def allowed(user_id: int, category: str, prefs: dict | None = None,
            local_dt: datetime.datetime | None = None) -> bool:
    """The full per-send gate: valid category + enabled + not in quiet hours."""
    if category not in CATEGORIES:
        return False
    prefs = prefs if prefs is not None else get(user_id)
    if not category_enabled(prefs, category):
        return False
    local_dt = local_dt or local_now(prefs)
    if in_quiet_hours(prefs, local_dt):
        return False
    return True
