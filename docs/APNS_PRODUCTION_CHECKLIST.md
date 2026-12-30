# APNs Production Checklist — TestFlight / App Store transition

> **STATUS (notification system): COMPLETE & LIVE for all users in the sandbox
> APNs environment.** Copy, tone, categories, automatic tone rotation, global
> anti-spam limits (max 4 non-essential/user/day, ≥180 min apart, ≤1 non-essential
> per tick, essential trial-ending exempt), quiet hours, dedup and per-category
> preferences are all final and deployed. `PUSH_CAMPAIGNS_ENABLED=true`,
> `PUSH_TEST_USER_IDS` removed (all users).
>
> **THE ONLY REMAINING LAUNCH REQUIREMENT:** set **`APNS_USE_SANDBOX=false`** when
> cutting the TestFlight / App Store production build — after verifying production
> APNs credentials (the `.p8` key, Key ID, Team ID, bundle id). Until then the
> system intentionally targets sandbox-token (dev) devices only. No other code or
> config change is pending.

Reference document only. **Do not apply these changes until you are cutting the
TestFlight / App Store build.** During normal development (builds installed via
Xcode or `devicectl`) the settings stay as they are now.

---

## ⚠️ The one rule that catches everyone

**TestFlight uses the PRODUCTION APNs environment — same as the App Store.**

Sandbox (`development`) only works for **dev builds** installed directly via Xcode
or `devicectl`. The moment a build is uploaded to **TestFlight**, both changes in
this document are required, or push will silently fail (tokens get rejected and
pruned).

Make the two changes **in lockstep** with shipping the production build. Do not
flip them early — while you are still testing a dev build, flipping to production
will stop your dev-build pushes from working.

---

## Current state (development — correct for now)

| Setting | Current value | Where |
|---|---|---|
| `aps-environment` entitlement | `development` | `CaloriaClub/CaloriaClub.entitlements` (applies to Debug **and** Release) |
| `APNS_USE_SANDBOX` | `true` | Render → `caloria-api` → Environment |
| `PushManager.environment` (app) | `sandbox` in Debug / `production` in Release | `CaloriaClub/CaloriaClubApp.swift` — **already correct, no change** |
| APNs `.p8` auth key + `APNS_KEY_ID` / `APNS_TEAM_ID` / `APNS_BUNDLE_ID` | configured | Render — **works for both environments, no change** |

---

## Step 1 — iOS entitlement must be `aps-environment = production`

The entitlements file currently hardcodes `development` and applies to both the
Debug and Release build configurations. The archived (distribution-signed) build
that goes to Apple **must** carry `aps-environment = production`.

With **Automatic signing**, Xcode usually injects `production` at archive time when
signing with a distribution profile — but because the file hardcodes `development`,
**verify it; do not assume.**

### How to verify the archived build
1. In Xcode: **Product → Archive**.
2. Open **Window → Organizer → Archives**, select the new archive.
3. Verify the embedded entitlement is `production`, either:
   - via **Distribute App** export, then inspect, or
   - from Terminal on the exported/archived `.app`:
     ```bash
     codesign -d --entitlements - /path/to/Caloria.app
     ```
     Confirm the output shows:
     ```xml
     <key>aps-environment</key>
     <string>production</string>
     ```
4. **If it still shows `development`:** change the `aps-environment` value in
   `CaloriaClub/CaloriaClub.entitlements` to `production` for the Release build
   before uploading, then re-archive and re-verify.

---

## Step 2 — Render `APNS_USE_SANDBOX = false`

So the backend sends to the production APNs host (`api.push.apple.com`) instead of
the sandbox host. Production device tokens are rejected by the sandbox host and
vice-versa.

1. Render dashboard → **`caloria-api`** service → **Environment**.
2. Change **`APNS_USE_SANDBOX`** from `true` to **`false`**.
3. **Save Changes** (Render redeploys).

Do this in lockstep with shipping the production build (see the rule above).

---

## Step 3 — No action needed (already correct)

- **App token environment:** `PushManager.environment` already returns `production`
  for Release builds; the backend stores and sends per-token environment. No code
  change.
- **APNs auth key (`.p8`):** the same key works for **both** sandbox and
  production. **No new key, no re-upload.** `APNS_KEY_ID`, `APNS_TEAM_ID`,
  `APNS_BUNDLE_ID` stay as they are.
- **Push capability on the App ID:** already enabled (signed builds confirm it).

---

## Step 4 — Post-flip smoke test (after Step 1 + Step 2)

1. Install the production build via **TestFlight**, open it, reach the dashboard,
   tap **Allow** on the notification prompt.
2. Render Shell:
   ```bash
   python3 send_push.py "Prod test" "Hi"
   ```
3. **Expected:** `{'attempted': 1, 'delivered': 1, 'pruned': 0, 'configured': True}`
   and the notification arrives on the device.

### If it fails
| Output | Meaning | Fix |
|---|---|---|
| `delivered: 0, pruned: 1` | Environment mismatch | Confirm **both** Step 1 (entitlement `production`) **and** Step 2 (`APNS_USE_SANDBOX=false`) are set |
| `attempted: 0` | No token registered | Open the app, reach the dashboard, tap Allow, rerun |
| `configured: False` | Credentials not loaded | Re-check the `.p8` Secret File + `APNS_*` env vars on Render |

---

## Rollback

To return to development testing (dev build via Xcode/devicectl):
1. Set Render `APNS_USE_SANDBOX` back to `true`.
2. Ensure the dev build's entitlement is `development` (default).

---

## Verified status at time of writing

Development-environment push is fully implemented and verified on a physical
device: registration, permission priming, token refresh, logout deregistration,
invalid-token pruning, and the account-switch lifecycle
(A receives → logout `attempted: 0` → B receives). Backend tests: `tests/test_push.py`
18/18. The two steps above are the only remaining items for the production release.
