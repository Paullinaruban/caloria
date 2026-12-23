#!/usr/bin/env python3
"""Community safety / UGC-moderation tests (App Store Guideline 1.2).

Self-contained: temp SQLite DB, no network. OpenAI isn't called (no key in tests),
so API moderation fails OPEN — but the LOCAL hard screen and all report/block/
sanction enforcement are exercised directly.

Run:  python3 tests/test_community_safety.py
"""
import os
import sys
import tempfile
import datetime

os.environ.setdefault("CALORIA_DB",
                      tempfile.NamedTemporaryFile(prefix="caloria_safety_", suffix=".db",
                                                  delete=False).name)
os.environ.setdefault("STRIPE_SECRET_KEY", "sk_test_dummy")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db          # noqa: E402
import config      # noqa: E402
import auth        # noqa: E402
import community   # noqa: E402
import admin       # noqa: E402
import moderation  # noqa: E402
db.init_db()
community._ensure()

_uid = 0


def make_user(email=None, admin_email=False):
    global _uid
    _uid += 1
    email = email or f"u{_uid}@test.dev"
    with db.cursor() as c:
        cur = c.execute(
            "INSERT INTO users (email, name, pw_salt, pw_hash, plan, created_at) VALUES (?,?,?,?,?,?)",
            (email, f"User {_uid}", "s", "h", "premium",
             datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")),
        )
        uid = cur.lastrowid
    community.ensure_profile(auth._get_user(uid))
    return uid


_passed = _failed = 0
_tests = []


def test(desc):
    def deco(fn):
        _tests.append((desc, fn)); return fn
    return deco


@test("1  moderation local screen blocks an explicit threat")
def _():
    r = moderation.check(text="I will kill you")
    assert r["allowed"] is False and r["reason"], r


@test("2  moderation allows benign text (API fail-open when unconfigured)")
def _():
    r = moderation.check(text="Just hit a new protein goal, feeling great!")
    assert r["allowed"] is True, r


@test("3  create_post rejects a threatening post (nothing stored)")
def _():
    uid = make_user()
    try:
        community.create_post(uid, "win", "kill yourself loser")
        assert False, "threatening post should be rejected"
    except community.CommunityError as e:
        assert e.code == 422 and "revise" in e.message.lower() or "blocked" in e.message.lower(), e
    assert community.feed(uid) == [], "rejected post must not be stored"


@test("4  report: file once, dedupe on second identical report")
def _():
    author = make_user(); reporter = make_user()
    pid = community.create_post(author, "win", "a normal post")
    r1 = community.report_content(reporter, "post", content_id=pid, reason="spam", description="x")
    assert r1["already"] is False, r1
    r2 = community.report_content(reporter, "post", content_id=pid, reason="spam")
    assert r2["already"] is True, "duplicate report must be de-duped"


@test("5  cannot report your own content; invalid reason coerced to 'other'")
def _():
    author = make_user()
    pid = community.create_post(author, "win", "my own post")
    try:
        community.report_content(author, "post", content_id=pid, reason="harassment")
        assert False, "self-report must be rejected"
    except community.CommunityError:
        pass
    other = make_user()
    community.report_content(other, "post", content_id=pid, reason="not-a-real-reason")
    with db.cursor() as c:
        row = c.execute("SELECT reason FROM content_reports WHERE content_id=? AND reporter_id=?",
                        (pid, other)).fetchone()
    assert row["reason"] == "other", row["reason"]


@test("6  block hides both directions in the feed")
def _():
    a = make_user(); b = make_user()
    pa = community.create_post(a, "win", "post by A")
    pb = community.create_post(b, "win", "post by B")
    community.block_user(a, b)
    a_feed = {p["id"] for p in community.feed(a)}
    b_feed = {p["id"] for p in community.feed(b)}
    assert pb not in a_feed, "A must not see B after blocking"
    assert pa not in b_feed, "B must not see A (block is bidirectional)"
    assert community.blocked_list(a)[0]["user_id"] == b
    community.unblock_user(a, b)
    assert pb in {p["id"] for p in community.feed(a)}, "unblock restores visibility"


@test("7  blocked member's profile is hidden")
def _():
    a = make_user(); b = make_user()
    community.block_user(a, b)
    try:
        community.get_profile(b, viewer_id=a)
        assert False, "blocked profile should be hidden"
    except community.CommunityError as e:
        assert e.code == 404, e


@test("8  admin ban blocks posting; audit logged; report resolved")
def _():
    adm = make_user(email="admin@test.dev")
    offender = make_user(); reporter = make_user()
    pid = community.create_post(offender, "win", "borderline post")
    community.report_content(reporter, "post", content_id=pid, reason="harassment")
    rid = None
    with db.cursor() as c:
        rid = c.execute("SELECT id FROM content_reports WHERE content_id=?", (pid,)).fetchone()["id"]
    admin_row = auth._get_user(adm)
    # Remove the content.
    res = admin.report_action(admin_row, rid, "ban", note="repeat offender")
    assert res["status"] == "resolved", res
    # Offender can no longer post.
    try:
        community.create_post(offender, "win", "another post")
        assert False, "banned user must not post"
    except community.CommunityError as e:
        assert e.code == 403, e
    # Report marked resolved + audit entry exists.
    with db.cursor() as c:
        st = c.execute("SELECT status FROM content_reports WHERE id=?", (rid,)).fetchone()["status"]
        n = c.execute("SELECT COUNT(*) n FROM moderation_actions WHERE report_id=? AND action='ban'", (rid,)).fetchone()["n"]
    assert st == "resolved" and n == 1, (st, n)


@test("9  admin remove_content deletes the reported post")
def _():
    adm = auth._get_user(make_user(email="admin2@test.dev"))
    author = make_user(); reporter = make_user()
    pid = community.create_post(author, "win", "to be removed")
    community.report_content(reporter, "post", content_id=pid, reason="spam")
    with db.cursor() as c:
        rid = c.execute("SELECT id FROM content_reports WHERE content_id=?", (pid,)).fetchone()["id"]
    admin.report_action(adm, rid, "remove_content")
    assert community.feed(author) == [] or pid not in {p["id"] for p in community.feed(author)}


@test("10 list_reports returns counts + preview; suspend sets a future expiry")
def _():
    adm = auth._get_user(make_user(email="admin3@test.dev"))
    offender = make_user(); reporter = make_user()
    pid = community.create_post(offender, "win", "spammy spam")
    community.report_content(reporter, "post", content_id=pid, reason="spam")
    with db.cursor() as c:
        rid = c.execute("SELECT id FROM content_reports WHERE content_id=? ORDER BY id DESC",
                        (pid,)).fetchone()["id"]
    admin.report_action(adm, rid, "suspend", suspend_days=7)
    row = auth._get_user(offender)
    assert row["community_suspended_until"], "suspend must set an expiry"
    try:
        community.create_post(offender, "win", "during suspension")
        assert False, "suspended user must not post"
    except community.CommunityError as e:
        assert e.code == 403
    data = admin.list_reports()
    assert "counts" in data and isinstance(data["reports"], list)


@test("11 block prevents COMMENTING both directions; unrelated user can comment")
def _():
    a = make_user(); b = make_user(); c_ = make_user()
    pa = community.create_post(a, "win", "A's post")
    community.block_user(a, b)              # A blocks B
    # B cannot comment on A's post (A blocked B)
    try:
        community.add_comment(b, pa, "let me in"); assert False, "blocked B must not comment on A"
    except community.CommunityError as e:
        assert e.code == 403, e
    # And the reverse direction: A cannot comment on B's post either (bidirectional)
    pb = community.create_post(b, "win", "B's post")
    try:
        community.add_comment(a, pb, "hi"); assert False, "A must not comment on B (bidirectional)"
    except community.CommunityError as e:
        assert e.code == 403, e
    # An unrelated member can still comment (no regression)
    community.add_comment(c_, pa, "nice work!")
    assert any("nice work" in cm["text"] for cm in community.comments(pa, viewer_id=c_))


@test("12 block prevents LIKING both directions; unrelated user can like")
def _():
    a = make_user(); b = make_user(); c_ = make_user()
    pa = community.create_post(a, "win", "A's likeable post")
    community.block_user(b, a)              # B blocks A (reverse ownership of the block)
    # A cannot like B-blocked relationship → A likes A's own? use B's post:
    pb = community.create_post(b, "win", "B's post")
    try:
        community.toggle_like(a, pb); assert False, "A must not like B after block"
    except community.CommunityError as e:
        assert e.code == 403, e
    # B cannot like A's post (bidirectional)
    try:
        community.toggle_like(b, pa); assert False, "B must not like A (bidirectional)"
    except community.CommunityError as e:
        assert e.code == 403, e
    # Unrelated member can like (no regression)
    r = community.toggle_like(c_, pa)
    assert r["liked"] is True and r["likes"] == 1, r


@test("13 moderation FAIL-CLOSED rejects when API is unavailable; fail-open allows")
def _():
    saved_key = config.OPENAI_API_KEY
    saved_flag = getattr(config, "MODERATION_FAIL_CLOSED", False)
    try:
        config.OPENAI_API_KEY = ""          # force the 'unconfigured/unavailable' path
        config.MODERATION_FAIL_CLOSED = True
        r = moderation.check_text("a perfectly benign sentence")
        assert r["allowed"] is False, ("fail-closed must reject when moderation unavailable", r)
        config.MODERATION_FAIL_CLOSED = False
        r2 = moderation.check_text("a perfectly benign sentence")
        assert r2["allowed"] is True, ("fail-open must allow when operational-but-unconfigured", r2)
    finally:
        config.OPENAI_API_KEY = saved_key
        config.MODERATION_FAIL_CLOSED = saved_flag


@test("14 feed & comments expose user_id; another member's profile loads")
def _():
    a = make_user(); b = make_user()
    pb = community.create_post(b, "win", "B post for profile test")
    community.add_comment(b, pb, "B comment")
    # Feed rows (as the client receives them) must carry user_id for the report/block
    # menu and the member-profile link — regression guard for the author_id/user_id bug.
    fa = community.feed(a)
    assert fa and all("user_id" in p for p in fa), "feed posts must include user_id"
    bp = next(p for p in fa if p["id"] == pb)
    assert bp["user_id"] == b, ("feed user_id must be the author", bp["user_id"], b)
    cms = community.comments(pb, viewer_id=a)
    assert cms and all("user_id" in c for c in cms), "comments must include user_id"
    # A normal member's profile loads for another viewer (what powers "open profile").
    prof = community.get_profile(b, a)
    assert prof and prof["user_id"] == b and prof["stats"]["posts"] >= 1, prof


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
