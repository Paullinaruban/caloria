"""push.py — device-token storage + fan-out send for user-facing APNs push.

Thin layer over apns.py: stores/updates device tokens (idempotent), lists them,
sends an alert to many users, and prunes tokens Apple reports as dead (410 /
BadDeviceToken) so we never keep pushing to uninstalled apps.
"""
from __future__ import annotations

import apns
import db


def register_token(token: str, user_id: int | None, environment: str = "sandbox",
                   platform: str = "ios") -> bool:
    """Upsert a device token (unique by token). Re-registering refreshes its
    user/environment/timestamp. Returns False on an obviously invalid token."""
    token = (token or "").strip()
    if not token or len(token) < 32:
        return False
    env = "sandbox" if (environment or "").lower() != "production" else "production"
    with db.cursor() as c:
        c.execute(
            "INSERT INTO device_tokens (token, user_id, platform, environment, updated_at) "
            "VALUES (?,?,?,?,datetime('now')) ON CONFLICT(token) DO UPDATE SET "
            "user_id=excluded.user_id, platform=excluded.platform, "
            "environment=excluded.environment, updated_at=datetime('now')",
            (token, user_id, platform, env),
        )
    return True


def delete_token(token: str) -> None:
    with db.cursor() as c:
        c.execute("DELETE FROM device_tokens WHERE token = ?", ((token or "").strip(),))


def tokens_for_env(sandbox: bool) -> list[str]:
    env = "sandbox" if sandbox else "production"
    with db.cursor() as c:
        rows = c.execute("SELECT token FROM device_tokens WHERE environment = ?", (env,)).fetchall()
    return [r["token"] for r in rows]


def tokens_for_user(user_id: int) -> list[str]:
    with db.cursor() as c:
        rows = c.execute("SELECT token FROM device_tokens WHERE user_id = ?", (user_id,)).fetchall()
    return [r["token"] for r in rows]


def send_to_tokens(tokens: list[str], title: str, body: str,
                   payload_extra: dict | None = None,
                   collapse_id: str | None = None) -> dict:
    """Send to the given tokens, prune any Apple reports dead, and return a summary."""
    configured = apns.sendable()
    results = apns.send(tokens, title, body, payload_extra=payload_extra, collapse_id=collapse_id)
    delivered = sum(1 for r in results if r.ok)
    pruned = 0
    detail = ""
    for r in results:
        if r.should_delete:
            delete_token(r.token)
            pruned += 1
    if delivered == 0:
        if not configured:
            detail = "apns_not_configured"
        elif not tokens:
            detail = "no_device_tokens"
        else:
            # Surface the first real APNs failure reason (status + Apple reason).
            bad = next((r for r in results if not r.ok), None)
            detail = f"apns {bad.status} {bad.reason}".strip() if bad else "no_result"
    return {"attempted": len(results), "delivered": delivered, "pruned": pruned,
            "configured": configured, "detail": detail}


def broadcast(title: str, body: str, collapse_id: str | None = None) -> dict:
    """Send an announcement to EVERY registered token in the current APNs
    environment (sandbox or production per config.APNS_USE_SANDBOX)."""
    import config
    return send_to_tokens(tokens_for_env(config.APNS_USE_SANDBOX), title, body,
                          collapse_id=collapse_id)
