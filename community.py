"""Supermodel Wellness Club — members community (stdlib + SQLite).

Profiles, posts (wins / food / workout / progress / transformation), likes,
comments, follows, a gamified level system, and a Success Wall (transformation
posts). No external services. Tables are created lazily so db.py is untouched.
"""
from __future__ import annotations

import datetime
import json

import db
import imagevalid
import moderation

VALID_REASONS = {"harassment", "bullying", "inappropriate", "spam",
                 "sexual", "hate", "other"}


class CommunityError(Exception):
    """User-facing community error (moderation rejection, sanction, bad input)."""
    def __init__(self, message, code=400):
        super().__init__(message)
        self.message = message
        self.code = code


def _col(row, key, default=None):
    """Row/dict-safe column getter."""
    try:
        v = row[key]
        return default if v is None else v
    except (KeyError, IndexError, TypeError):
        try:
            return row.get(key, default)  # type: ignore[union-attr]
        except AttributeError:
            return default


def _assert_can_participate(uid: int) -> None:
    """Block banned / currently-suspended members from posting or commenting."""
    import auth
    row = auth._get_user(uid)
    if not row:
        raise CommunityError("Account not found.", 404)
    if _col(row, "community_banned"):
        raise CommunityError("Your access to the Community has been removed for "
                             "violating the Community Guidelines.", 403)
    until = _col(row, "community_suspended_until")
    if until:
        try:
            if datetime.datetime.utcnow() < datetime.datetime.strptime(str(until)[:19], "%Y-%m-%dT%H:%M:%S"):
                raise CommunityError("You’re temporarily suspended from posting in the "
                                     "Community. Please review the Community Guidelines.", 403)
        except ValueError:
            pass


def _blocked_ids(uid: int) -> set:
    """Everyone the viewer blocked OR who blocked the viewer (hidden both ways)."""
    if not uid:
        return set()
    with db.cursor() as c:
        rows = c.execute(
            "SELECT blocked_id AS x FROM user_blocks WHERE blocker_id=? "
            "UNION SELECT blocker_id AS x FROM user_blocks WHERE blocked_id=?",
            (uid, uid),
        ).fetchall()
    return {r["x"] for r in rows}

# (min_points, level_number, name)
LEVELS = [
    (0, 1, "New Member"),
    (50, 2, "Glow-Up Girl"),
    (150, 3, "Model In Progress"),
    (350, 4, "Runway Ready"),
    (700, 5, "Supermodel Status"),
]
_AVATARS = ["🌸", "💎", "👑", "🦋", "🌺", "✨", "🪩", "🌷", "💫", "🕊️"]
POST_TYPES = {"win", "food", "workout", "progress", "transformation"}
# Marketing base so social proof reads aspirational from day one.
_SOCIAL_BASE = 12400


def _ensure():
    with db.cursor() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS member_profiles (
            user_id INTEGER PRIMARY KEY, username TEXT, bio TEXT, avatar TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        # avatar_img holds an uploaded profile photo (data URL); avatar is the emoji fallback.
        cols = [r["name"] for r in c.execute("PRAGMA table_info(member_profiles)")]
        if "avatar_img" not in cols:
            c.execute("ALTER TABLE member_profiles ADD COLUMN avatar_img TEXT")
        c.execute("""CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            type TEXT NOT NULL DEFAULT 'win', text TEXT, image TEXT, image2 TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_posts_created ON posts(id DESC)")
        c.execute("""CREATE TABLE IF NOT EXISTS post_likes (
            post_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            PRIMARY KEY (post_id, user_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS post_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, post_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, text TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        c.execute("""CREATE TABLE IF NOT EXISTS follows (
            follower_id INTEGER NOT NULL, followee_id INTEGER NOT NULL,
            PRIMARY KEY (follower_id, followee_id))""")

        # ---- UGC safety / moderation (App Store Guideline 1.2) ----
        # Reports filed by users against content or members.
        c.execute("""CREATE TABLE IF NOT EXISTS content_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reporter_id INTEGER NOT NULL,
            reported_user_id INTEGER,
            content_type TEXT NOT NULL,          -- post | comment | profile
            content_id INTEGER,                  -- post/comment id (NULL for profile)
            reason TEXT NOT NULL,                -- harassment|bullying|inappropriate|spam|sexual|hate|other
            description TEXT,
            status TEXT NOT NULL DEFAULT 'pending',   -- pending|reviewing|resolved|dismissed
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            resolved_at TEXT, resolved_by INTEGER, resolution TEXT)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_reports_status ON content_reports(status, id DESC)")
        # One active report per reporter per piece of content (anti-spam).
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_report_once "
                  "ON content_reports(reporter_id, content_type, content_id, reported_user_id)")

        # User-to-user blocks (enforced server-side, both directions).
        c.execute("""CREATE TABLE IF NOT EXISTS user_blocks (
            blocker_id INTEGER NOT NULL, blocked_id INTEGER NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (blocker_id, blocked_id))""")

        # Audit log of every moderation/admin action.
        c.execute("""CREATE TABLE IF NOT EXISTS moderation_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_id INTEGER, admin_email TEXT,
            action TEXT NOT NULL,                -- remove_content|dismiss|warn|suspend|ban|unban|reviewing
            target_user_id INTEGER,
            content_type TEXT, content_id INTEGER,
            report_id INTEGER, note TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")

        # Per-account community sanctions (additive columns on users).
        ucols = [r["name"] for r in c.execute("PRAGMA table_info(users)")]
        if "community_banned" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN community_banned INTEGER NOT NULL DEFAULT 0")
        if "community_suspended_until" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN community_suspended_until TEXT")
        if "community_warnings" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN community_warnings INTEGER NOT NULL DEFAULT 0")


# ---------- profiles ----------
def ensure_profile(user_row) -> None:
    _ensure()
    uid = user_row["id"]
    with db.cursor() as c:
        row = c.execute("SELECT 1 FROM member_profiles WHERE user_id = ?", (uid,)).fetchone()
        if row:
            return
        base = (user_row["name"] or (user_row["email"] or "member").split("@")[0]).strip()
        username = "".join(ch for ch in base if ch.isalnum() or ch in " _-").strip()[:24] or f"member{uid}"
        c.execute(
            "INSERT INTO member_profiles (user_id, username, bio, avatar) VALUES (?,?,?,?)",
            (uid, username, "Building my supermodel era 💫", _AVATARS[uid % len(_AVATARS)]),
        )


def _level(points: int) -> dict:
    cur = LEVELS[0]
    for lv in LEVELS:
        if points >= lv[0]:
            cur = lv
    idx = LEVELS.index(cur)
    nxt = LEVELS[idx + 1] if idx + 1 < len(LEVELS) else None
    if nxt:
        span = nxt[0] - cur[0]
        pct = round(min(100, (points - cur[0]) / span * 100)) if span else 100
    else:
        pct = 100
    return {"level": cur[1], "name": cur[2], "points": points,
            "next_at": nxt[0] if nxt else None, "progress": pct}


def _points(c, uid: int) -> int:
    """Compute points using an ALREADY-OPEN cursor (avoids re-locking)."""
    posts = c.execute("SELECT COUNT(*) n FROM posts WHERE user_id=?", (uid,)).fetchone()["n"]
    transf = c.execute("SELECT COUNT(*) n FROM posts WHERE user_id=? AND type='transformation'", (uid,)).fetchone()["n"]
    likes = c.execute("SELECT COUNT(*) n FROM post_likes l JOIN posts p ON p.id=l.post_id WHERE p.user_id=?", (uid,)).fetchone()["n"]
    comments = c.execute("SELECT COUNT(*) n FROM post_comments WHERE user_id=?", (uid,)).fetchone()["n"]
    return posts * 10 + transf * 20 + likes * 3 + comments * 2


def points_for(uid: int) -> int:
    with db.cursor() as c:
        return _points(c, uid)


def post_count(uid: int) -> int:
    """How many community posts this user has created (0 if none)."""
    _ensure()
    with db.cursor() as c:
        return c.execute("SELECT COUNT(*) n FROM posts WHERE user_id=?", (uid,)).fetchone()["n"]


def get_profile(uid: int, viewer_id=None) -> dict:
    _ensure()
    # A blocked member's profile is hidden from the viewer (and vice-versa).
    if viewer_id and int(uid) != int(viewer_id) and uid in _blocked_ids(viewer_id):
        raise CommunityError("This profile isn’t available.", 404)
    with db.cursor() as c:
        p = c.execute("SELECT mp.*, u.name FROM member_profiles mp JOIN users u ON u.id=mp.user_id WHERE mp.user_id=?", (uid,)).fetchone()
        if not p:
            return None
        followers = c.execute("SELECT COUNT(*) n FROM follows WHERE followee_id=?", (uid,)).fetchone()["n"]
        following = c.execute("SELECT COUNT(*) n FROM follows WHERE follower_id=?", (uid,)).fetchone()["n"]
        post_n = c.execute("SELECT COUNT(*) n FROM posts WHERE user_id=?", (uid,)).fetchone()["n"]
        is_following = False
        if viewer_id and viewer_id != uid:
            is_following = bool(c.execute("SELECT 1 FROM follows WHERE follower_id=? AND followee_id=?", (viewer_id, uid)).fetchone())
        pts = _points(c, uid)
    return {
        "user_id": uid, "username": p["username"], "bio": p["bio"], "avatar": p["avatar"],
        "avatar_img": p["avatar_img"],
        "stats": {"posts": post_n, "followers": followers, "following": following},
        "level": _level(pts), "is_following": is_following, "is_me": viewer_id == uid,
    }


def update_profile(uid: int, username=None, bio=None, avatar=None, avatar_img=None) -> dict:
    _ensure()
    with db.cursor() as c:
        if username is not None:
            c.execute("UPDATE member_profiles SET username=? WHERE user_id=?", (str(username).strip()[:24] or "member", uid))
        if bio is not None:
            c.execute("UPDATE member_profiles SET bio=? WHERE user_id=?", (str(bio).strip()[:200], uid))
        if avatar is not None and str(avatar).strip():
            c.execute("UPDATE member_profiles SET avatar=? WHERE user_id=?", (str(avatar).strip()[:8], uid))
        if avatar_img is not None:
            img = imagevalid.clean_image_data_url(avatar_img)
            c.execute("UPDATE member_profiles SET avatar_img=? WHERE user_id=?", (img, uid))
    return get_profile(uid, uid)


# ---------- posts / feed ----------
def create_post(uid: int, ptype: str, text: str, image=None, image2=None) -> int:
    _ensure()
    _assert_can_participate(uid)
    ptype = ptype if ptype in POST_TYPES else "win"
    # Only store properly-formatted image data URLs; drop anything else (never
    # persist arbitrary/oversized/scriptable strings in an image field).
    image = imagevalid.clean_image_data_url(image)
    image2 = imagevalid.clean_image_data_url(image2)
    # Automated moderation BEFORE publishing (text + each image). Rejected content
    # is never stored; the reason is surfaced to the user.
    m = moderation.check(text=text or "", image_data_url=image or "")
    if not m["allowed"]:
        raise CommunityError(m["reason"], 422)
    if image2:
        m2 = moderation.check(image_data_url=image2)
        if not m2["allowed"]:
            raise CommunityError(m2["reason"], 422)
    with db.cursor() as c:
        c.execute(
            "INSERT INTO posts (user_id, type, text, image, image2) VALUES (?,?,?,?,?)",
            (uid, ptype, str(text or "").strip()[:600], image, image2),
        )
        return c.lastrowid


def _post_dict(r, viewer_id, c) -> dict:
    likes = c.execute("SELECT COUNT(*) n FROM post_likes WHERE post_id=?", (r["id"],)).fetchone()["n"]
    liked = bool(c.execute("SELECT 1 FROM post_likes WHERE post_id=? AND user_id=?", (r["id"], viewer_id)).fetchone())
    ncom = c.execute("SELECT COUNT(*) n FROM post_comments WHERE post_id=?", (r["id"],)).fetchone()["n"]
    lvl = _level(_points(c, r["user_id"]))
    return {
        "id": r["id"], "type": r["type"], "text": r["text"], "image": r["image"], "image2": r["image2"],
        # Expose the author id as BOTH author_id (legacy) and user_id. The client's
        # report/block menu and "open member profile" link read user_id; without it
        # they got `undefined`, which broke the profile lookup and hid the ⋯ menu.
        "created_at": r["created_at"], "author_id": r["user_id"], "user_id": r["user_id"],
        "username": r["username"], "avatar": r["avatar"], "avatar_img": r["avatar_img"],
        "level": lvl["level"], "level_name": lvl["name"],
        "likes": likes, "liked": liked, "comments": ncom,
    }


def feed(viewer_id: int, ptype=None, author_id=None, limit=60) -> list:
    _ensure()
    q = ("SELECT p.*, mp.username, mp.avatar, mp.avatar_img FROM posts p "
         "JOIN member_profiles mp ON mp.user_id=p.user_id WHERE 1=1")
    args = []
    if ptype:
        q += " AND p.type=?"; args.append(ptype)
    if author_id:
        q += " AND p.user_id=?"; args.append(author_id)
    q += " ORDER BY p.id DESC LIMIT ?"; args.append(limit)
    blocked = _blocked_ids(viewer_id)
    with db.cursor() as c:
        rows = c.execute(q, tuple(args)).fetchall()
        # Server-side block enforcement: never return posts from blocked members
        # (or members who blocked the viewer).
        return [_post_dict(r, viewer_id, c) for r in rows if r["user_id"] not in blocked]


def toggle_like(uid: int, post_id: int) -> dict:
    _ensure()
    _assert_can_interact(uid, post_id)  # block enforcement (both directions)
    with db.cursor() as c:
        ex = c.execute("SELECT 1 FROM post_likes WHERE post_id=? AND user_id=?", (post_id, uid)).fetchone()
        if ex:
            c.execute("DELETE FROM post_likes WHERE post_id=? AND user_id=?", (post_id, uid))
            liked = False
        else:
            c.execute("INSERT OR IGNORE INTO post_likes (post_id, user_id) VALUES (?,?)", (post_id, uid))
            liked = True
        n = c.execute("SELECT COUNT(*) n FROM post_likes WHERE post_id=?", (post_id,)).fetchone()["n"]
    return {"liked": liked, "likes": n}


def add_comment(uid: int, post_id: int, text: str) -> None:
    _ensure()
    _assert_can_participate(uid)
    _assert_can_interact(uid, post_id)  # block enforcement (both directions)
    t = str(text or "").strip()[:400]
    if not t:
        return
    m = moderation.check_text(t)
    if not m["allowed"]:
        raise CommunityError(m["reason"], 422)
    with db.cursor() as c:
        c.execute("INSERT INTO post_comments (post_id, user_id, text) VALUES (?,?,?)", (post_id, uid, t))


def comments(post_id: int, viewer_id: int = None) -> list:
    _ensure()
    blocked = _blocked_ids(viewer_id) if viewer_id else set()
    with db.cursor() as c:
        rows = c.execute(
            "SELECT cm.id, cm.user_id, cm.text, cm.created_at, mp.username, mp.avatar, mp.avatar_img FROM post_comments cm "
            "JOIN member_profiles mp ON mp.user_id=cm.user_id WHERE cm.post_id=? ORDER BY cm.id ASC LIMIT 100",
            (post_id,),
        ).fetchall()
    return [{"id": r["id"], "user_id": r["user_id"], "text": r["text"], "created_at": r["created_at"],
             "username": r["username"], "avatar": r["avatar"], "avatar_img": r["avatar_img"]}
            for r in rows if r["user_id"] not in blocked]


# ---------------- reports & blocking (user-facing) ----------------
def _author_of(content_type: str, content_id) -> int | None:
    with db.cursor() as c:
        if content_type == "post":
            r = c.execute("SELECT user_id FROM posts WHERE id=?", (content_id,)).fetchone()
        elif content_type == "comment":
            r = c.execute("SELECT user_id FROM post_comments WHERE id=?", (content_id,)).fetchone()
        else:
            return None
    return r["user_id"] if r else None


def _assert_can_interact(uid: int, post_id: int) -> None:
    """Server-side block enforcement for interactions. A member cannot like or
    comment on a post whose author has blocked them — or whom they have blocked
    (checked both directions via _blocked_ids). Raises CommunityError(403).
    This backs up the feed/comment visibility filtering so a blocked user cannot
    reach the author through a direct API call either."""
    author = _author_of("post", post_id)
    if author is not None and int(author) != int(uid) and author in _blocked_ids(uid):
        raise CommunityError("You can no longer interact with this member.", 403)


def report_content(reporter_id: int, content_type: str, content_id=None,
                   reported_user_id=None, reason: str = "other", description: str = "") -> dict:
    """File a report against a post, comment or profile. De-duplicated: a second
    report of the same content by the same user is a no-op (anti-spam)."""
    _ensure()
    content_type = (content_type or "").lower()
    if content_type not in ("post", "comment", "profile"):
        raise CommunityError("Invalid report target.", 400)
    reason = (reason or "other").lower()
    if reason not in VALID_REASONS:
        reason = "other"
    if content_type == "profile":
        reported_user_id = reported_user_id or content_id
        content_id = None
    elif not reported_user_id:
        reported_user_id = _author_of(content_type, content_id)
    if not reported_user_id:
        raise CommunityError("Couldn’t find the content to report.", 404)
    if int(reported_user_id) == int(reporter_id):
        raise CommunityError("You can’t report your own content.", 400)
    desc = str(description or "").strip()[:1000]
    with db.cursor() as c:
        dup = c.execute(
            "SELECT 1 FROM content_reports WHERE reporter_id=? AND content_type=? "
            "AND content_id IS ? AND reported_user_id=?",
            (reporter_id, content_type, content_id, reported_user_id),
        ).fetchone()
        if dup:
            return {"ok": True, "already": True}
        c.execute(
            "INSERT INTO content_reports (reporter_id, reported_user_id, content_type, "
            "content_id, reason, description) VALUES (?,?,?,?,?,?)",
            (reporter_id, reported_user_id, content_type, content_id, reason, desc),
        )
    return {"ok": True, "already": False}


def block_user(blocker_id: int, blocked_id: int) -> dict:
    _ensure()
    if int(blocker_id) == int(blocked_id):
        raise CommunityError("You can’t block yourself.", 400)
    with db.cursor() as c:
        if not c.execute("SELECT 1 FROM users WHERE id=?", (blocked_id,)).fetchone():
            raise CommunityError("User not found.", 404)
        c.execute("INSERT OR IGNORE INTO user_blocks (blocker_id, blocked_id) VALUES (?,?)",
                  (blocker_id, blocked_id))
    return {"ok": True, "blocked_id": blocked_id}


def unblock_user(blocker_id: int, blocked_id: int) -> dict:
    _ensure()
    with db.cursor() as c:
        c.execute("DELETE FROM user_blocks WHERE blocker_id=? AND blocked_id=?",
                  (blocker_id, blocked_id))
    return {"ok": True, "blocked_id": blocked_id}


def blocked_list(uid: int) -> list:
    _ensure()
    with db.cursor() as c:
        rows = c.execute(
            "SELECT b.blocked_id, b.created_at, mp.username, mp.avatar, mp.avatar_img "
            "FROM user_blocks b LEFT JOIN member_profiles mp ON mp.user_id=b.blocked_id "
            "WHERE b.blocker_id=? ORDER BY b.created_at DESC", (uid,),
        ).fetchall()
    return [{"user_id": r["blocked_id"], "username": r["username"] or "member",
             "avatar": r["avatar"], "avatar_img": r["avatar_img"], "created_at": r["created_at"]}
            for r in rows]


# ---------------- admin moderation ----------------
def delete_post(post_id: int) -> dict:
    """Remove a post and all its likes & comments. Returns {ok, deleted}."""
    _ensure()
    with db.cursor() as c:
        n = c.execute("DELETE FROM posts WHERE id=?", (post_id,)).rowcount
        c.execute("DELETE FROM post_likes WHERE post_id=?", (post_id,))
        c.execute("DELETE FROM post_comments WHERE post_id=?", (post_id,))
    return {"ok": True, "deleted": n > 0}


def delete_comment(comment_id: int) -> dict:
    """Remove a single comment. Returns {ok, deleted}."""
    _ensure()
    with db.cursor() as c:
        n = c.execute("DELETE FROM post_comments WHERE id=?", (comment_id,)).rowcount
    return {"ok": True, "deleted": n > 0}


def toggle_follow(uid: int, target: int) -> dict:
    _ensure()
    if uid == target:
        return {"following": False}
    with db.cursor() as c:
        ex = c.execute("SELECT 1 FROM follows WHERE follower_id=? AND followee_id=?", (uid, target)).fetchone()
        if ex:
            c.execute("DELETE FROM follows WHERE follower_id=? AND followee_id=?", (uid, target))
            return {"following": False}
        c.execute("INSERT OR IGNORE INTO follows (follower_id, followee_id) VALUES (?,?)", (uid, target))
        return {"following": True}


def wall(viewer_id: int, limit=60) -> list:
    return feed(viewer_id, ptype="transformation", limit=limit)


def stats() -> dict:
    _ensure()
    with db.cursor() as c:
        members = c.execute("SELECT COUNT(*) n FROM member_profiles").fetchone()["n"]
        posts = c.execute("SELECT COUNT(*) n FROM posts").fetchone()["n"]
    return {"members_display": _SOCIAL_BASE + members, "members": members, "posts": posts}
