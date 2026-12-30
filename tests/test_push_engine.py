"""Tests for the automated push retention engine (pushengine + pushprefs + pushcopy).

No real APNs: push.send_to_tokens is monkeypatched to record calls. Uses a temp DB.
Run: python3 tests/test_push_engine.py
"""
import datetime
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ["CALORIA_DB"] = os.path.join(tempfile.mkdtemp(), "pushtest.db")
os.environ.setdefault("PUSH_DEFAULT_TZ", "America/New_York")
os.environ["PUSH_MAX_MARKETING_PER_DAY"] = "2"

import db  # noqa: E402

db.init_db()

import config  # noqa: E402
import pushcopy  # noqa: E402
import pushengine  # noqa: E402
import pushprefs  # noqa: E402
import push  # noqa: E402
import workout  # noqa: E402

workout._ensure_table()
with db.cursor() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS coach_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, role TEXT, content TEXT,
        image TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")

_passed = _failed = 0


def ok(cond, label):
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  \033[92mPASS\033[0m {label}")
    else:
        _failed += 1
        print(f"  \033[91mFAIL\033[0m {label}")


# Capture sends instead of hitting Apple.
_sent = []


def _fake_send(tokens, title, body, payload_extra=None, collapse_id=None):
    _sent.append({"tokens": list(tokens), "title": title, "body": body,
                  "link": (payload_extra or {}).get("link"), "collapse": collapse_id})
    return {"attempted": len(tokens), "delivered": len(tokens), "pruned": 0, "configured": True}


push.send_to_tokens = _fake_send


def mk_user(email, **cols):
    with db.cursor() as c:
        c.execute("INSERT INTO users (email, name, pw_salt, pw_hash, plan) VALUES (?,?,?,?,?)",
                  (email, cols.get("name", "Bestie"), "s", "h", cols.get("plan", "premium")))
        uid = c.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()["id"]
        for k, v in cols.items():
            if k in ("name", "plan"):
                continue
            try:
                c.execute(f"UPDATE users SET {k}=? WHERE id=?", (v, uid))
            except Exception:
                pass
    # a sandbox device token so the user is a candidate
    push.register_token("t" * 40 + str(uid).zfill(4), uid, environment="sandbox")
    return uid


def noon(prefs):
    tz = pushprefs.tzinfo_for(prefs)
    return datetime.datetime.now(tz).replace(hour=12, minute=45, second=0, microsecond=0)


TODAY = datetime.date.today().isoformat()
YESTERDAY = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
OLD = (datetime.date.today() - datetime.timedelta(days=10)).isoformat()


def add_meal(uid, when):
    with db.cursor() as c:
        c.execute("INSERT INTO meals (user_id, name, data_json, created_at) VALUES (?,?,?,?)",
                  (uid, "meal", "{}", when + " 12:00:00"))

# ---- copy: every trigger has >=1 variant, marketing ones >=2 ------------------
missing = [t["key"] for t in pushengine.TRIGGERS
           if "copy" in t and not pushcopy.variations(t["copy"])]
# dynamic-copy triggers (reengage) must resolve to real copy for every flavor/tier
dyn_keys = ["reengage_24h", "reengage_3d", "reengage_7d", "reengage_14d",
            "reengage_workout", "reengage_meal", "reengage_coach", "reengage_scan"]
missing += [k for k in dyn_keys if not pushcopy.variations(k)]
ok(not missing, f"1 every trigger/variant has copy (missing: {missing})")
ok(all(len(pushcopy.variations(k)) >= 2 for k in
       ("daily_motivation", "discover_scan", "sub_premium_unused", "reengage_7d")),
   "2 marketing categories have multiple variations")

# ---- quiet hours blocks everything -------------------------------------------
u = mk_user("quiet@t.co", created_at=OLD, profile_json='{"a":1}')
pr = pushprefs.get(u)
mid = pushprefs.local_now(pr).replace(hour=3, minute=0)  # inside default quiet 21->8
ok(pushengine.evaluate_user(u, now_local=mid) == [], "3 quiet hours → nothing due")

# ---- meal_midday (reminder for an established logger): due when nothing today ---
u = mk_user("meal@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=5)
add_meal(u, YESTERDAY)   # established logger (meals_total > 0)
pr = pushprefs.get(u)
due = pushengine.evaluate_user(u, now_local=noon(pr))
ok(any(d["trigger"]["key"] == "meal_midday" for d in due), "4 meal_midday due when no meal today")
add_meal(u, TODAY)
due = pushengine.evaluate_user(u, now_local=noon(pr))
ok(not any(d["trigger"]["key"] == "meal_midday" for d in due), "5 meal_midday suppressed after logging")

# ---- workout reminder: only with a plan + not done; never after completion ----
u = mk_user("wo@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
pr = pushprefs.get(u)
evening = pushprefs.local_now(pr).replace(hour=17, minute=45)
due = pushengine.evaluate_user(u, now_local=evening)
ok(not any(d["trigger"]["key"] == "workout_reminder" for d in due), "6 no workout reminder without a plan")
with db.cursor() as c:
    c.execute("INSERT INTO active_workout (user_id, data_json) VALUES (?,?)", (u, "{}"))
due = pushengine.evaluate_user(u, now_local=evening)
ok(any(d["trigger"]["key"] == "workout_reminder" for d in due), "7 workout reminder with a plan + not done")
with db.cursor() as c:
    c.execute("INSERT INTO workout_completions (user_id, date) VALUES (?,?)", (u, TODAY))
due = pushengine.evaluate_user(u, now_local=evening)
ok(not any(d["trigger"]["key"] == "workout_reminder" for d in due),
   "8 workout reminder NEVER after completion")
ok(any(d["trigger"]["key"] == "workout_completed" for d in due),
   "9 workout_completed celebration fires after completion")

# ---- feature discovery suppressed once feature used --------------------------
u = mk_user("disc@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=0)
pr = pushprefs.get(u)
mid_day = pushprefs.local_now(pr).replace(hour=14, minute=0)
due = pushengine.evaluate_user(u, now_local=mid_day)
ok(any(d["trigger"]["key"] == "discover_scan" for d in due), "10 discover_scan when never scanned")
u2 = mk_user("disc2@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=3)
due = pushengine.evaluate_user(u2, now_local=mid_day)
ok(not any(d["trigger"]["key"] == "discover_scan" for d in due), "11 discover_scan suppressed after a scan")

# ---- streak milestone --------------------------------------------------------
u = mk_user("streak@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
with db.cursor() as c:
    for i in range(3):  # today, -1, -2  → streak 3
        d = (datetime.date.today() - datetime.timedelta(days=i)).isoformat()
        c.execute("INSERT INTO daily_rituals (user_id, date, energy) VALUES (?,?,?)", (u, d, "Good"))
pushprefs.set_prefs(u, {"tone": "sweet"})  # {n} substitution is a Sweet-tone copy feature
pr = pushprefs.get(u)
due = pushengine.evaluate_user(u, now_local=pushprefs.local_now(pr).replace(hour=14))
ok(any(d["trigger"]["key"] == "streak_milestone" and "3" in (d["msg"]["title"] + d["msg"]["body"])
       for d in due), "12 streak_milestone at 3 days")

# ---- subscription filtering: sub_trial relevance only when trialing ----------
# Tested at the trigger-relevance level (independent of the marketing cap).
_sub_trial = next(t for t in pushengine.TRIGGERS if t["key"] == "sub_trial")
u = mk_user("trial@t.co", created_at=OLD, profile_json='{"a":1}', subscription_status="trialing",
            scans_used=0)
_dt = pushprefs.local_now(pushprefs.get(u)).replace(hour=14)
ok(_sub_trial["relevant"](pushengine.signals(u), _dt), "13 sub_trial relevant for a trialing user")
u2 = mk_user("active@t.co", created_at=OLD, profile_json='{"a":1}', subscription_status="active",
             scans_used=5)
ok(not _sub_trial["relevant"](pushengine.signals(u2), _dt), "14 sub_trial not for a non-trial user")

# ---- category toggle off ------------------------------------------------------
u = mk_user("toggle@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
pushprefs.set_prefs(u, {"meal_tracking": 0})
pr = pushprefs.get(u)
due = pushengine.evaluate_user(u, now_local=noon(pr))
ok(not any(d["category"] == "meal_tracking" for d in due), "15 meal_tracking off → no meal pushes")

# ---- marketing cap ------------------------------------------------------------
u = mk_user("cap@t.co", created_at=OLD, profile_json='{"a":0}', scans_used=0)
# not onboarded so discover_* won't fire; create many marketing-eligible by inactivity
with db.cursor() as c:
    c.execute("UPDATE users SET profile_json=? WHERE id=?", ('{"a":1}', u))
pr = pushprefs.get(u)
dt = pushprefs.local_now(pr).replace(hour=9, minute=0)  # morning slot + others
due = pushengine.evaluate_user(u, now_local=dt)
mk = [d for d in due if d["marketing"]]
ok(len(mk) <= config.PUSH_MAX_MARKETING_PER_DAY, f"16 marketing cap respected in one eval ({len(mk)})")

# ---- idempotency: send twice → only one actual send --------------------------
_sent.clear()
u = mk_user("idem@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=5)
add_meal(u, YESTERDAY)   # established logger → meal_midday fires at noon
pr = pushprefs.get(u)
dt = noon(pr)
due1 = pushengine.evaluate_user(u, now_local=dt)
n1 = pushengine.send_due(u, due1, max_per_user=20)   # drain fully to test dedup, not the cap
due2 = pushengine.evaluate_user(u, now_local=dt)  # same period
n2 = pushengine.send_due(u, due2, max_per_user=20)
ok(n1 >= 1 and n2 == 0, f"17 idempotent: first send {n1}, duplicate send {n2}")
midday_sends = [s for s in _sent if s["link"] == "scan"]
ok(len(midday_sends) >= 1, "18 send carried the deep link (scan)")

# ---- test-user restriction ----------------------------------------------------
config.PUSH_TEST_USER_IDS = {u}
cands = pushengine._candidate_user_ids()
ok(cands == [u], f"19 PUSH_TEST_USER_IDS restricts candidates to test users ({cands})")
config.PUSH_TEST_USER_IDS = set()

# ---- process_all respects the gate (disabled → nothing) -----------------------
_sent.clear()
config.PUSH_CAMPAIGNS_ENABLED = False
# run_scheduler gate uses push_campaigns_ready(); process_all itself always runs,
# but the scheduler only calls it when ready. Verify the ready() gate is False here.
ok(config.push_campaigns_ready() is False, "20 push_campaigns_ready() False when disabled")

# ===========================================================================
# Re-engagement engine extension
# ===========================================================================
def mk_inactive(email, last_active_days_ago, **cols):
    u = mk_user(email, created_at=OLD, profile_json='{"a":1}', **cols)
    d = (datetime.date.today() - datetime.timedelta(days=last_active_days_ago)).isoformat()
    with db.cursor() as c:
        c.execute("INSERT INTO daily_rituals (user_id, date, energy) VALUES (?,?,?)", (u, d, "Good"))
    return u


def reengage_item(uid):
    pr = pushprefs.get(uid)
    due = pushengine.evaluate_user(uid, now_local=pushprefs.local_now(pr).replace(hour=14))
    return next((d for d in due if d["trigger"]["key"] == "reengage"), None)


# ---- inactivity tiers 24h / 3d / 7d / 14d ------------------------------------
u1 = mk_inactive("in1@t.co", 1, scans_used=1)
it = reengage_item(u1)
ok(it is not None and "24h" in it["dedup_key"], "21 inactivity tier 24h at 1 day")
u3 = mk_inactive("in3@t.co", 4, scans_used=1)
ok((reengage_item(u3) or {}).get("dedup_key", "").startswith("reengage:3d"), "22 tier 3d at 4 days")
u7 = mk_inactive("in7@t.co", 9, scans_used=1)
ok((reengage_item(u7) or {}).get("dedup_key", "").startswith("reengage:7d"), "23 tier 7d at 9 days")
u14 = mk_inactive("in14@t.co", 20, scans_used=1)
ok((reengage_item(u14) or {}).get("dedup_key", "").startswith("reengage:14d"), "24 tier 14d at 20 days")

# day-2 gap sends nothing (between 24h and 3d tiers)
u2gap = mk_inactive("in2@t.co", 2, scans_used=1)
ok(reengage_item(u2gap) is None, "25 no inactivity push on day 2 (between tiers)")

# ---- one per episode: after sending, the SAME tier/episode won't resend -------
pr = pushprefs.get(u7)
due = pushengine.evaluate_user(u7, now_local=pushprefs.local_now(pr).replace(hour=14))
n = pushengine.send_due(u7, due, max_per_user=20)
due2 = pushengine.evaluate_user(u7, now_local=pushprefs.local_now(pr).replace(hour=14))
ok(n >= 1 and not any(d["trigger"]["key"] == "reengage" for d in due2),
   "26 inactivity: one message per tier/episode (no repeat)")

# ---- reset on return: active today → no inactivity; welcome_back fires --------
with db.cursor() as c:
    c.execute("INSERT INTO daily_rituals (user_id, date, energy) VALUES (?,?,?)", (u7, TODAY, "Good"))
pr = pushprefs.get(u7)
due = pushengine.evaluate_user(u7, now_local=pushprefs.local_now(pr).replace(hour=14))
ok(not any(d["trigger"]["key"] == "reengage" for d in due), "27 return resets inactivity (no stale push)")
ok(any(d["trigger"]["key"] == "welcome_back" for d in due), "28 welcome_back fires on return after a gap")

# ---- personalized re-engagement by dominant behavior -------------------------
uw = mk_inactive("rew@t.co", 9, scans_used=1)
with db.cursor() as c:
    c.execute("INSERT INTO workout_completions (user_id, date) VALUES (?,?)",
              (uw, (datetime.date.today() - datetime.timedelta(days=9)).isoformat()))
it = reengage_item(uw)
ok(it is not None and it["link"] == "workout", "29 re-engagement personalized → workout link for an ex-exerciser")
um = mk_inactive("rem@t.co", 9, scans_used=1)
add_meal(um, (datetime.date.today() - datetime.timedelta(days=9)).isoformat())
it = reengage_item(um)
ok(it is not None and it["link"] == "scan", "30 re-engagement personalized → meal/scan link for a logger")

# ---- new-user activation: first meal + no workout plan -----------------------
ua = mk_user("act@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=0)
pr = pushprefs.get(ua)
due = pushengine.evaluate_user(ua, now_local=pushprefs.local_now(pr).replace(hour=14))
ok(any(d["trigger"]["key"] == "activate_first_meal" for d in due), "31 activate_first_meal when never logged")
ok(any(d["trigger"]["key"] == "activate_workout_plan" for d in due), "32 activate_workout_plan when no plan")

# ---- positive reinforcement: first meal + first coach ------------------------
uf = mk_user("firstmeal@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
add_meal(uf, TODAY)  # their only meal, logged today
pr = pushprefs.get(uf)
due = pushengine.evaluate_user(uf, now_local=pushprefs.local_now(pr).replace(hour=14))
ok(any(d["trigger"]["key"] == "first_meal" for d in due), "33 first_meal celebration on first-ever meal")
uc = mk_user("firstcoach@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
with db.cursor() as c:
    c.execute("INSERT INTO coach_messages (user_id, role, content, created_at) VALUES (?,?,?,?)",
              (uc, "user", "hi", TODAY + " 10:00:00"))
due = pushengine.evaluate_user(uc, now_local=pushprefs.local_now(pr).replace(hour=14))
ok(any(d["trigger"]["key"] == "first_coach" for d in due), "34 first_coach celebration on first interaction")

# ---- trial expiration reminder (real timestamp only) -------------------------
ut = mk_user("trialend@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1,
             subscription_status="trialing", iap_expires_at=TODAY)
pr = pushprefs.get(ut)
due = pushengine.evaluate_user(ut, now_local=pushprefs.local_now(pr).replace(hour=14))
ok(any(d["trigger"]["key"] == "trial_ending" for d in due), "35 trial_ending when trial ends within 1 day")
ut2 = mk_user("trialfar@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1,
              subscription_status="trialing",
              iap_expires_at=(datetime.date.today() + datetime.timedelta(days=10)).isoformat())
due = pushengine.evaluate_user(ut2, now_local=pushprefs.local_now(pr).replace(hour=14))
ok(not any(d["trigger"]["key"] == "trial_ending" for d in due), "36 no trial_ending when far from expiry")

# ---- decision engine priority: subscription info outranks marketing ----------
due_sorted = pushengine.evaluate_user(ut, now_local=pushprefs.local_now(pr).replace(hour=9))
if due_sorted:
    prios = [d["priority"] for d in due_sorted]
    ok(prios == sorted(prios), "37 due list is priority-ordered (most relevant first)")
else:
    ok(False, "37 due list present")

# ---- adaptive: a chronic ignorer gets marketing throttled --------------------
ug = mk_user("ignore@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=5)
with db.cursor() as c:
    for i in range(8):  # 8 marketing sends, none opened, within 14d
        c.execute("INSERT INTO push_history (user_id, category, trigger_key, dedup_key, "
                  "title, body, status, created_at) VALUES (?,?,?,?,?,?, 'sent', datetime('now'))",
                  (ug, "daily_motivation", "daily_motivation", f"old{i}", "t", "b"))
ok(pushengine._marketing_cap_for(ug) == 1, "38 adaptive: >=6 marketing, 0 opens → cap throttled to 1")
# opening one resets to the normal cap
with db.cursor() as c:
    c.execute("UPDATE push_history SET opened_at=datetime('now') WHERE user_id=? AND dedup_key='old0'", (ug,))
ok(pushengine._marketing_cap_for(ug) == config.PUSH_MAX_MARKETING_PER_DAY,
   "39 adaptive: an open resets the marketing cap")

# ---- mark_opened + analytics open rate ---------------------------------------
_sent.clear()
uo = mk_user("opened@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=5)
add_meal(uo, YESTERDAY)
pr = pushprefs.get(uo)
due = pushengine.evaluate_user(uo, now_local=noon(pr))
pushengine.send_due(uo, due)
dk = next(d["dedup_key"] for d in due if d["trigger"]["key"] == "meal_midday")
ok(pushengine.mark_opened(uo, dk) is True, "40 mark_opened records a tap")
ok(pushengine.mark_opened(uo, dk) is False, "41 mark_opened is idempotent")
st = pushengine.stats()
ok(st["totals"]["opened"] >= 1 and st["open_rate_pct"] is not None, "42 stats expose opens + open rate")
ok(any(c["category"] == "meal_tracking" and c["opened"] >= 1 for c in st["by_category"]),
   "43 stats open counts are per-category")

# ---- DEBUG / TEST HARNESS (on-device verification helpers) -------------------
scen = pushengine.debug_scenarios()
ok(isinstance(scen, list) and "reengage" in scen and "welcome" in scen,
   "44 debug_scenarios lists every fireable trigger")

_sent.clear()
ud = mk_user("debugfire@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=5)
r = pushengine.debug_fire(ud, "welcome")
ok(r.get("sent") and r.get("delivered", 0) > 0 and len(_sent) == 1,
   "45 debug_fire sends ONE push for a named trigger")

_sent.clear()
r = pushengine.debug_fire(ud, "reengage", days=14)
ok(r.get("relevant") and r.get("sent") and r.get("category") == "daily_motivation",
   "46 debug_fire('reengage', days=14) fires the 14-day re-engagement")

# quiet-hours suppression (deterministic via monkeypatch)
_orig_quiet = pushprefs.in_quiet_hours
pushprefs.in_quiet_hours = lambda prefs, dt: True
_sent.clear()
rq = pushengine.debug_fire(ud, "welcome", respect_quiet=True)
ok(rq.get("in_quiet_hours") and not rq.get("sent") and len(_sent) == 0,
   "47 debug_fire respects quiet hours when asked (no send)")
pushprefs.in_quiet_hours = _orig_quiet

# simulate inactivity end-to-end (fresh history so the earlier debug sends don't
# consume today's marketing cap — the cap itself is covered by tests 37-39)
pushengine.debug_reset(ud)
_sent.clear()
sim = pushengine.debug_simulate(ud, 14, respect_quiet=False)
ok(sim["reengage_tier"] == "14d" and any(d["trigger"] == "reengage" for d in sim["due"]) and sim["sent_count"] >= 1,
   "48 debug_simulate(14) escalates to the 14-day tier and sends")

# becoming active again STOPS the inactivity sequence
sim0 = pushengine.debug_simulate(ud, 0, respect_quiet=False)
ok(sim0["reengage_tier"] is None and not any(d["trigger"] == "reengage" for d in sim0["due"]),
   "49 debug_simulate(0)=active-again → re-engagement stops")

# reset clears only the caller's history
pushengine.debug_reset(ud)
with db.cursor() as c:
    n_hist = c.execute("SELECT COUNT(*) n FROM push_history WHERE user_id=?", (ud,)).fetchone()["n"]
ok(n_hist == 0, "50 debug_reset clears the caller's push_history")

# ---- fire ANY copy message individually + stacking (unique collapse) ---------
keys = pushengine.debug_copy_keys()
ok(len(keys) >= 25 and "reengage_14d" in keys and "first_meal" in keys and "welcome_back" in keys,
   "51 debug_copy_keys exposes every distinct message")

_sent.clear()
r = pushengine.debug_fire_copy(ud, "reengage_14d")
_expected_14d = {v["title"] for v in pushcopy.variations("reengage_14d")}
ok(r.get("sent") and _sent and _sent[-1]["title"] in _expected_14d,
   "52 debug_fire_copy sends the exact message by key")

# two fires of the SAME key get DISTINCT collapse ids (stack, not replace)
_sent.clear()
_ = pushengine.debug_fire_copy(ud, "welcome_back")
_ = pushengine.debug_fire_copy(ud, "welcome_back")
ok(len(_sent) == 2 and _sent[0]["collapse"] != _sent[1]["collapse"],
   "53 debug sends use unique collapse ids (stack on the lock screen)")

# ---- simulate BYPASSES the marketing cap (so the tester sees it) -------------
us = mk_user("simcap@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=5)
with db.cursor() as c:  # pre-fill the marketing budget for today
    for i in range(5):
        c.execute("INSERT INTO push_history (user_id, category, trigger_key, dedup_key, "
                  "title, body, status, created_at) VALUES (?,?,?,?,?,?, 'sent', datetime('now'))",
                  (us, "daily_motivation", "daily_motivation", f"cap{i}", "t", "b"))
sim = pushengine.debug_simulate(us, 7, respect_quiet=False)
ok(any(d["trigger"] == "reengage" for d in sim["due"]) and sim["sent_count"] >= 1,
   "54 debug_simulate ignores the marketing cap (re-engagement still fires in test)")

# ---------------------------------------------------------------------------
# CATEGORY ISOLATION — every toggle controls ONLY its own category's content.
# ---------------------------------------------------------------------------
def _due_at(uid, hour, minute=45):
    pr = pushprefs.get(uid)
    dt = datetime.datetime.now(pushprefs.tzinfo_for(pr)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)
    return pushengine.evaluate_user(uid, now_local=dt)

# New categories exist and map 1:1.
ok("hydration" in pushprefs.CATEGORIES and "coach_checkin" in pushprefs.CATEGORIES,
   "55 hydration + coach_checkin are real categories")

# Hydration fires in its waking-hour slots, and its copy is hydration copy only.
uh = mk_user("hydr@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=5)
due = _due_at(uh, 10, 0)  # hydration_am slot
hyd = [d for d in due if d["category"] == "hydration"]
_hyd_bodies = set().union(*[{v["body"] for v in pushcopy.variations("hydration", t)}
                            for t in ("sweet", "sassy", "roast")])
ok(hyd and all(d["msg"]["body"] in _hyd_bodies for d in hyd),
   "56 hydration slot fires with hydration copy")
# Toggle hydration OFF → no hydration pushes at all.
pushprefs.set_prefs(uh, {"hydration": 0})
ok(not any(d["category"] == "hydration" for d in _due_at(uh, 10, 0)),
   "57 hydration OFF → zero hydration pushes")

# Meal reminders fire for an onboarded user who hasn't logged today (no lifetime
# meal required), and logging today suppresses them.
um = mk_user("mealr@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=5)
ok(any(d["trigger"]["key"] == "meal_breakfast" for d in _due_at(um, 8, 45)),
   "58 meal breakfast reminder fires for onboarded user with no meal today")
add_meal(um, TODAY)  # logged today → meal reminders stop
ok(not any(d["category"] == "meal_tracking" and d["trigger"]["key"].startswith("meal_")
           for d in _due_at(um, 12, 45)),
   "59 logging a meal today suppresses further meal reminders")

# AI Coach check-in belongs to coach_checkin and is gated by that toggle.
uc = mk_user("coachr@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=5,
             iap_active=1, iap_expires_at=(datetime.date.today()+datetime.timedelta(days=30)).isoformat())
due = _due_at(uc, 19, 0)
ok(any(d["trigger"]["key"] == "coach_checkin" and d["category"] == "coach_checkin" for d in due),
   "60 coach check-in fires under the coach_checkin category")
pushprefs.set_prefs(uc, {"coach_checkin": 0})
ok(not any(d["category"] == "coach_checkin" for d in _due_at(uc, 19, 0)),
   "61 AI Coach OFF → zero coach_checkin pushes")

# THE LEAK FIX: a meal-dominant inactive user with Meal Reminders OFF must NOT get
# meal-flavored re-engagement — it falls back to a neutral Daily Motivation line.
uml = mk_inactive("leak@t.co", 9)          # dominant behavior = meal (has a past meal)
add_meal(uml, (datetime.date.today() - datetime.timedelta(days=9)).isoformat())
it = reengage_item(uml)
# Inactive users are always Sweet; verify it's the meal-reengage copy by BODY and that
# it belongs to the Meal Reminders category (the leak-fix).
_meal_reng = set().union(*[{v["body"] for v in pushcopy.variations("reengage_meal", t)}
                           for t in ("sweet", "sassy", "roast")])
ok(it and it["category"] == "meal_tracking" and it["msg"]["body"] in _meal_reng,
   "62 meal-dominant re-engagement is a Meal Reminder (Sweet, since inactive)")
pushprefs.set_prefs(uml, {"meal_tracking": 0})   # user opted out of meal reminders
it2 = reengage_item(uml)
ok(it2 and it2["category"] == "daily_motivation" and it2["msg"]["title"] not in
   {v["title"] for v in pushcopy.variations("reengage_meal")},
   "63 Meal Reminders OFF → re-engagement does NOT send meal content (falls back to motivation)")
# ...and with BOTH meal + motivation OFF, re-engagement is fully suppressed.
pushprefs.set_prefs(uml, {"daily_motivation": 0})
ok(reengage_item(uml) is None,
   "64 meal + motivation OFF → no re-engagement push leaks through")

# Enable ONLY meal_tracking (everything else off) → nothing but meal content is due.
usolo = mk_user("solo@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=5)
pushprefs.set_prefs(usolo, {k: (1 if k == "meal_tracking" else 0) for k in pushprefs.CATEGORIES})
allcat = {d["category"] for d in _due_at(usolo, 8, 45)} | {d["category"] for d in _due_at(usolo, 12, 45)}
ok(allcat <= {"meal_tracking"},
   f"65 only Meal Reminders ON → only meal_tracking fires ({sorted(allcat)})")

# ---------------------------------------------------------------------------
# REAL app-activity tracking (last_seen_at) drives inactivity — #1/#4/#5.
# ---------------------------------------------------------------------------
def _set_last_seen(uid, when_iso):
    with db.cursor() as c:
        c.execute("UPDATE users SET last_seen_at=? WHERE id=?", (when_iso, uid))

# A user inactive by DATA for 9 days but who OPENED the app today is NOT inactive,
# and re-engagement is suppressed (opening the app resets the sequence).
uopen = mk_inactive("reopened@t.co", 9, scans_used=1)
_set_last_seen(uopen, datetime.datetime.utcnow().isoformat())
sig = pushengine.signals(uopen)
ok(sig["days_inactive"] == 0 and sig["reengage_tier"] is None and sig["active_today"],
   "66 opening the app (last_seen today) clears inactivity")
ok(reengage_item(uopen) is None, "67 no outdated re-engagement after the user returns")

# Back-compat: inactive by data with NO app-open recorded → still re-engages.
uold = mk_inactive("stale@t.co", 9, scans_used=1)
ok((reengage_item(uold) or {}).get("dedup_key", "").startswith("reengage:7d"),
   "68 inactive (no app-open data) still triggers re-engagement")

# Inactivity derived purely from last app-open when the user logs nothing.
uls = mk_user("lastseen@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
_set_last_seen(uls, (datetime.date.today() - datetime.timedelta(days=9)).isoformat() + " 10:00:00")
sig = pushengine.signals(uls)
ok(sig["days_inactive"] == 9 and sig["reengage_tier"] == "7d",
   "69 inactivity computed from last app-open when there's no logging")

# Streak counts LOGGING only — mere app-opens don't inflate it.
ok(pushengine.signals(uopen)["streak"] == 0,
   "70 opening the app does not inflate the logging streak")

# #10: trial_ending is ESSENTIAL → fires even when the marketing cap is exhausted.
ut = mk_user("tend@t.co", created_at=OLD, profile_json='{"a":1}', subscription_status="trialing",
             iap_expires_at=(datetime.date.today() + datetime.timedelta(days=1)).isoformat(),
             scans_used=5)
with db.cursor() as c:  # exhaust today's marketing budget
    for i in range(config.PUSH_MAX_MARKETING_PER_DAY + 2):
        c.execute("INSERT INTO push_history (user_id, category, trigger_key, dedup_key, "
                  "title, body, status, created_at) VALUES (?,?,?,?,?,?, 'sent', datetime('now'))",
                  (ut, "subscription_retention", "x", f"mkt{i}", "t", "b"))
due = _due_at(ut, 10, 0)
te = next((d for d in due if d["trigger"]["key"] == "trial_ending"), None)
ok(te is not None and not te["marketing"],
   "71 essential trial_ending is kept separate from the marketing cap")

# ---------------------------------------------------------------------------
# TONE LIBRARY — Sweet / Sassy / Roast pools are all retained.
# ---------------------------------------------------------------------------
sweet_h = {v["body"] for v in pushcopy.variations("hydration", "sweet")}
sassy_h = {v["body"] for v in pushcopy.variations("hydration", "sassy")}
roast_h = {v["body"] for v in pushcopy.variations("hydration", "roast")}
ok("Water break, gorgeous? 💧" in sassy_h, "72 sassy hydration uses the warm copy")
ok(sassy_h and sweet_h and sassy_h.isdisjoint(sweet_h), "73 sassy copy is distinct from sweet")
ok("Water: still undefeated. Go get some, bestie. 💧" in roast_h, "74 roast pool retained (warm/cheeky)")

# Signature warm lines are present in the right categories (replaces earlier harsh copy).
_must_have = [
    ("daily_motivation", "Little steps still count — keep going, you."),
    ("workout_reminder", "Your next little win starts with movement. ✨"),
    ("coach_checkin", "Let's talk goals whenever you're ready. 💬"),
    ("streak_milestone", "Look at your progress 🔥 {n} days!"),
    ("reengage_7d", "Your journey is still here, exactly where you left it. 🌱"),
]
ok(all(body in {v["body"] for v in pushcopy.variations(k, "sassy")} for k, body in _must_have),
   "75 warm signature messages present in the right categories")

# ---------------------------------------------------------------------------
# AUTOMATIC TONE ROTATION (no user-facing tone choice).
# ---------------------------------------------------------------------------
_sig_norm = {"active_today": False}             # active-but-not-highly-engaged
_sig_eng = {"active_today": True, "streak": 5}  # highly engaged

# A fresh active user starts at Sweet (rotation position 0).
urot = mk_user("rot@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
ok(pushengine.rotation_tone(urot, _sig_norm) == "sweet", "76 fresh user starts on Sweet (pos 0)")

# Cadence is 2 Sweet : 1 Sassy, advancing only when we record a delivery.
seq = []
for _ in range(4):
    seq.append(pushengine.rotation_tone(urot, _sig_norm))
    pushengine.advance_rotation(urot, seq[-1])
ok(seq == ["sweet", "sweet", "sassy", "sweet"], f"77 rotation cadence is 2 Sweet : 1 Sassy ({seq})")

# Position persists (survives restarts): a fresh read reflects the advanced pos.
ok(pushengine._rotation_pos(urot) == 4 and pushengine.rotation_tone(urot, _sig_norm) == "sweet",
   "78 rotation position persists across reads/restarts")

# A FAILED delivery (no device token) must NOT advance the rotation.
ufail = mk_user("rotfail@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
with db.cursor() as c:
    c.execute("DELETE FROM device_tokens WHERE user_id=?", (ufail,))
item = {"trigger": pushengine._trigger_by_key("daily_motivation"), "dedup_key": "rtfail:1",
        "msg": {"title": "t", "body": "b"}, "link": "home", "category": "daily_motivation",
        "tone": "sweet", "rotation": True, "marketing": True, "priority": 6}
pushengine.send_due(ufail, [item])
ok(pushengine._rotation_pos(ufail) == 0, "79 failed delivery does not advance the rotation")

# Different users have INDEPENDENT rotation positions.
ua = mk_user("rota@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
ub = mk_user("rotb@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
pushengine.advance_rotation(ua, "sweet"); pushengine.advance_rotation(ua, "sweet")
ok(pushengine._rotation_pos(ua) == 2 and pushengine._rotation_pos(ub) == 0,
   "80 rotation positions are per-user, not global")

# Highly-engaged users get a more playful cycle (Sweet, Sassy, Sassy).
ueng = mk_user("roteng@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
eseq = []
for _ in range(3):
    eseq.append(pushengine.rotation_tone(ueng, _sig_eng))
    pushengine.advance_rotation(ueng, eseq[-1])
ok(eseq == ["sweet", "sassy", "sassy"], f"81 engaged users get a more playful cycle ({eseq})")

# Roast is NEVER auto-scheduled, and inactive users are ALWAYS Sweet (never roast/sassy).
ok("roast" not in pushengine._ROTATION_NORMAL and "roast" not in pushengine._ROTATION_ENGAGED,
   "82 roast is never part of the automatic rotation")
uin = mk_inactive("inactone@t.co", 5, scans_used=1)
dueI = _due_at(uin, 14, 0)
reng = [d for d in dueI if d["trigger"]["key"] == "reengage"]
ok(reng and all(d["tone"] == "sweet" and not d["rotation"] for d in reng),
   "83 inactive-user re-engagement is always Sweet (never sassy/roast)")

# 14-day tier is ALWAYS Sweet (independent of rotation/engagement).
u14 = mk_user("tone14@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
sig14 = dict(pushengine.signals(u14)); sig14.update(
    {"days_inactive": 20, "reengage_tier": "14d", "reengage_episode": "e14",
     "active_today": False, "dominant_behavior": None})
nl = pushprefs.local_now(pushprefs.get(u14)).replace(hour=14, minute=0)
rr = next((d for d in pushengine.evaluate_user(u14, now_local=nl, sig=sig14)
           if d["trigger"]["key"] == "reengage"), None)
ok(rr and rr["tone"] == "sweet" and
   rr["msg"]["body"] in {v["body"] for v in pushcopy.variations("reengage_14d", "sweet")},
   "84 14-day re-engagement is always Sweet")

# Active (non-inactive) users follow the rotation (not force-swept to Sweet).
uact = mk_user("actfollow@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
sigA = dict(pushengine.signals(uact)); sigA.update({"has_workout_plan": True, "workout_today": False})
nlA = pushprefs.local_now(pushprefs.get(uact)).replace(hour=17, minute=45)
wrA = next((d for d in pushengine.evaluate_user(uact, now_local=nlA, sig=sigA, force_slots=True)
            if d["trigger"]["key"] == "workout_reminder"), None)
ok(wrA and wrA["rotation"] is True and wrA["tone"] in ("sweet", "sassy"),
   "85 active users follow the rotation (not forced Sweet)")

# ---------------------------------------------------------------------------
# SEND-TEST error surfacing (no false success).
# ---------------------------------------------------------------------------
usend = mk_user("sendtesterr@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
with db.cursor() as c:
    c.execute("DELETE FROM device_tokens WHERE user_id=?", (usend,))
rtest = pushengine.send_test(usend)
ok(rtest.get("sent") is False and rtest.get("detail") == "no_device_tokens" and rtest.get("note"),
   "86 send_test surfaces a no-device-token failure (never a false success)")

# ---------------------------------------------------------------------------
# COPY DEPTH — every category meets its per-tone minimum (real variety, not spam).
# ---------------------------------------------------------------------------
_CAT_KEYS = {
    "daily_motivation": (["daily_motivation"], 20),
    "meal": (["meal_breakfast", "meal_midday", "meal_dinner", "meal_evening", "meal_log"], 15),
    "hydration": (["hydration"], 15),
    "workout": (["workout_reminder"], 15),
    "coach": (["coach_checkin", "discover_coach"], 15),
    "streak": (["streak_milestone", "streak", "achievement"], 15),
    "feature": (["discover_scan", "discover_plan"], 12),
    "subscription": (["trial_ending", "sub_trial", "sub_premium_unused", "sub_inactive", "sub_new_subscriber"], 10),
    "reengage": (["reengage_24h", "reengage_3d", "reengage_7d", "reengage_14d",
                  "reengage_workout", "reengage_meal", "reengage_coach", "reengage_scan"], 15),
}
_depth_ok = True
_low = []
for _label, (_keys, _target) in _CAT_KEYS.items():
    for _tone in ("sweet", "sassy", "roast"):
        _n = sum(len(pushcopy._VARIANTS[_tone].get(_k, [])) for _k in _keys)
        if _n < _target:
            _depth_ok = False
            _low.append(f"{_label}/{_tone}={_n}<{_target}")
ok(_depth_ok, f"87 every category meets its per-tone message minimum (low: {_low})")

# No accidental duplicate bodies WITHIN a tone+key (each variant is unique).
_dups = []
for _tone in ("sweet", "sassy", "roast"):
    for _k, _opts in pushcopy._VARIANTS[_tone].items():
        _bodies = [(o["body"] if isinstance(o, dict) else o) for o in _opts]
        if len(_bodies) != len(set(_bodies)):
            _dups.append(f"{_tone}/{_k}")
ok(not _dups, f"88 no duplicate messages within a tone+category ({_dups})")

# No tone shames body/weight/food/appearance, or guilt-trips (keyword guard, all tones).
_banned = ("fat", "lazy", "ugly", "disgusting", "gross", "worthless", "overweight",
           "skinny", "calories you ate", "too much food", "ignored. rude", "ghost your",
           "math isn't mathing", "bold strategy", "bedroom to fridge")
_bad = []
for _tone in ("sweet", "sassy", "roast"):
    for _k, _opts in pushcopy._VARIANTS[_tone].items():
        for _o in _opts:
            _t = (_o if isinstance(_o, str) else _o.get("body", "")).lower()
            if any(b in _t for b in _banned):
                _bad.append((_tone, _k, _t))
ok(not _bad, f"89 no tone shames body/food/appearance or guilt-trips ({_bad})")

# ---------------------------------------------------------------------------
# evaluate_explain — read-only per-category eligibility report (staged-rollout aid).
# ---------------------------------------------------------------------------
uexp = mk_user("explain@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=5)
_noon = pushprefs.local_now(pushprefs.get(uexp)).replace(hour=14, minute=0)  # avoid quiet hours
rep = pushengine.evaluate_explain(uexp, now_local=_noon)
_labels = {r["category"] for r in rep["triggers"]}
ok(rep["triggers"] and {"Meal", "Hydration", "Workout", "AI Coach", "Daily Motivation",
                        "Streaks", "Feature Discovery", "Subscription", "Re-engagement"} <= _labels,
   "90 evaluate_explain reports all 9 user-facing categories")
ok(all(r["status"] in ("eligible", "skipped") and r["reason"] for r in rep["triggers"]),
   "91 every trigger has a status + a reason (nothing silently disabled)")
# Turning a category off shows as an explicit skip reason, not a silent drop.
pushprefs.set_prefs(uexp, {"hydration": 0})
rep2 = pushengine.evaluate_explain(uexp, now_local=_noon)
_hyd = [r for r in rep2["triggers"] if r["category"] == "Hydration"]
ok(_hyd and all(r["status"] == "skipped" and "turned off" in r["reason"] for r in _hyd),
   "92 a disabled category reports an explicit 'turned off' skip reason")

# ---------------------------------------------------------------------------
# Allowlisted test accounts are NOT adaptively throttled (staged-rollout safety).
# ---------------------------------------------------------------------------
ucap = mk_user("capexempt@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=5)
with db.cursor() as c:  # 12 unopened marketing sends → would normally throttle to 0
    for i in range(12):
        c.execute("INSERT INTO push_history (user_id, category, trigger_key, dedup_key, "
                  "title, body, status, created_at) VALUES (?,?,?,?,?,?, 'sent', datetime('now'))",
                  (ucap, "daily_motivation", "daily_motivation", f"capx{i}", "t", "b"))
config.PUSH_TEST_USER_IDS = set()
ok(pushengine._marketing_cap_for(ucap) == 0, "93 non-test user with many unopened marketing is throttled to 0")
config.PUSH_TEST_USER_IDS = {ucap}
ok(pushengine._marketing_cap_for(ucap) == config.PUSH_MAX_MARKETING_PER_DAY,
   "94 allowlisted test user keeps the base marketing cap (never throttled to 0)")
config.PUSH_TEST_USER_IDS = set()

# ---------------------------------------------------------------------------
# GLOBAL anti-spam: daily cap + min-gap + at most one non-essential per tick.
# ---------------------------------------------------------------------------
def _force_eligible_sig():
    s = dict.fromkeys(("meal_today", "checkin_today", "workout_today"), False)
    s.update({"onboarded": True, "has_workout_plan": True, "premium": True,
              "account_age_days": 30, "used_scan": False, "used_coach": False,
              "streak": 0, "reengage_tier": None, "active_today": True,
              "name": "", "meals_total": 3, "scans_used": 1, "achievements_today": [],
              "is_trial": False, "trial_days_left": None, "first_meal_today": False,
              "first_coach_today": False, "dominant_behavior": None})
    return s

ug = mk_user("global@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
nlm = pushprefs.local_now(pushprefs.get(ug)).replace(hour=11, minute=0)  # several slots open
due_all = pushengine.evaluate_user(ug, now_local=nlm, sig=_force_eligible_sig(), force_slots=True)
due_throttled = pushengine._apply_global_throttle(ug, due_all)
_non_ess = [d for d in due_throttled if not d["trigger"].get("essential")]
ok(len(due_all) > 1, f"95 multiple categories are eligible at once ({len(due_all)})")
ok(len(_non_ess) <= 1, f"96 global throttle keeps at most ONE non-essential push per tick ({len(_non_ess)})")

# After a recent real send, the min-gap blocks the next non-essential push.
with db.cursor() as c:
    c.execute("INSERT INTO push_history (user_id, category, trigger_key, dedup_key, title, body, "
              "status, created_at, sent_at) VALUES (?,?,?,?,?,?, 'sent', datetime('now'), datetime('now'))",
              (ug, "meal_tracking", "meal_midday", "meal_midday:today", "t", "b"))
due_gap = pushengine._apply_global_throttle(ug, pushengine.evaluate_user(
    ug, now_local=nlm, sig=_force_eligible_sig(), force_slots=True))
ok(not any(not d["trigger"].get("essential") for d in due_gap),
   "97 a recent send blocks the next non-essential push (min-gap cooldown)")

# Manual test/debug sends do NOT count toward the global daily cap.
utc = mk_user("globaltest@t.co", created_at=OLD, profile_json='{"a":1}', scans_used=1)
with db.cursor() as c:
    for i in range(6):
        c.execute("INSERT INTO push_history (user_id, category, trigger_key, dedup_key, title, body, "
                  "status, created_at, sent_at) VALUES (?,?,?,?,?,?, 'sent', datetime('now'), datetime('now'))",
                  (utc, "daily_motivation", "test", f"test:{i}", "t", "b"))
        c.execute("INSERT INTO push_history (user_id, category, trigger_key, dedup_key, title, body, "
                  "status, created_at, sent_at) VALUES (?,?,?,?,?,?, 'sent', datetime('now'), datetime('now'))",
                  (utc, "hydration", "hydration_am", f"dbg:hydration_am:{i}", "t", "b"))
ok(pushengine._real_sends_last_day(utc) == 0,
   "98 manual test/debug sends are excluded from the global daily count")

# Title openers VARY across categories (no single repeated opener like 'psst').
seedbase = nlm.timetuple().tm_yday + ug
titles = []
for key in ("meal_midday", "hydration", "workout_reminder", "coach_checkin",
            "daily_motivation", "streak_milestone", "discover_scan"):
    label = pushengine._REPORT_CATEGORY.get(key, "")
    m = pushcopy.pick(key, tone="sassy", seed=seedbase + pushengine._key_seed(key),
                      ctx={"n": 7, "name": ""}, category=label)
    titles.append(m["title"])
ok(len(set(titles)) >= 5, f"99 notification openers vary across categories ({sorted(set(titles))})")
ok(not all(t == titles[0] for t in titles), "100 openers are not a single repeated phrase")

print(f"\n{_passed} passed, {_failed} failed")
sys.exit(1 if _failed else 0)
