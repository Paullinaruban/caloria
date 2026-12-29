#!/usr/bin/env python3
"""send_push.py — manually broadcast an APNs push to all registered devices.

Run on the server (Render shell) or locally with the APNS_* env/secret set:

    python3 send_push.py "New feature!" "Meal planning just got smarter 💗"

Sends to every device token in the CURRENT APNs environment
(config.APNS_USE_SANDBOX → sandbox vs production). Dead tokens are pruned.
This is the user-facing equivalent of send_tomorrow.py (marketing email).
"""
import sys

import config
import push


def main() -> None:
    if len(sys.argv) < 3:
        print('usage: python3 send_push.py "<title>" "<body>"'); return
    title, body = sys.argv[1], sys.argv[2]
    if not config.apns_ready():
        print("APNs is not configured (set APNS_KEY_ID / APNS_TEAM_ID / APNS_BUNDLE_ID "
              "and APNS_PRIVATE_KEY_FILE or APNS_PRIVATE_KEY)."); return
    env = "sandbox" if config.APNS_USE_SANDBOX else "production"
    print(f"Broadcasting to {env} devices…")
    result = push.broadcast(title, body)
    print(f"Done: {result}")


if __name__ == "__main__":
    main()
