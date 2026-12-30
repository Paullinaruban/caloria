"""pushcopy.py — brand-voice copy for automated push notifications.

Voice: feminine, friendly, supportive, Gen Z, modern wellness lifestyle — like a
supportive wellness bestie. English only. NEVER guilt, body-shaming, aggressive
weight-loss language, or pressure. NEVER misleading renewal/billing claims.

Each trigger has MULTIPLE variations to avoid repetition. pick() rotates by a
per-user/per-day seed so the same person rarely sees the same line twice in a row.
Bodies may use {name}, {n}, {next} — missing keys are tolerated.
"""
from __future__ import annotations

# trigger_key -> list of {title, body} variants. The category + deep link are
# attached by pushengine.py (TRIGGERS), not here.
_VARIANTS: dict[str, list[dict]] = {
    # ---- Daily Motivation (marketing) -----------------------------------------
    "daily_motivation": [
        {"title": "Good morning, girlie! 💗", "body": "Your wellness era starts today. Let's make it a beautiful one."},
        {"title": "Rise and glow ✨", "body": "Your future self will thank you for showing up today."},
        {"title": "Morning, bestie ☀️", "body": "Small steps, big energy. Today is yours."},
        {"title": "A fresh start 🌸", "body": "You don't have to be perfect — just present. Let's do today together."},
        {"title": "Hi gorgeous 💫", "body": "One kind choice at a time. That's how your glow-up is built."},
    ],
    # ---- Welcome sequence (feature discovery) ---------------------------------
    "welcome": [
        {"title": "Welcome to Caloria Club 💗", "body": "You're officially part of the club. Let's start your wellness journey, bestie."},
        {"title": "So glad you're here ✨", "body": "This is your space to glow. Take a look around whenever you're ready."},
    ],
    # ---- Meal Tracking --------------------------------------------------------
    "meal_breakfast": [
        {"title": "Good morning! 🥑", "body": "Time for breakfast, bestie. Don't forget to fuel your body today."},
        {"title": "Breakfast o'clock ☀️", "body": "Start strong — snap or log your first meal and set the tone for the day."},
        {"title": "Morning fuel 🍓", "body": "A quick breakfast log keeps your glow (and your energy) going. 📸"},
    ],
    "meal_log": [
        {"title": "What's on your plate today? 🍽️", "body": "Let's track your nutrition — a quick log keeps your journey glowing."},
        {"title": "Don't forget to log 💗", "body": "Finish today's food diary in a few taps. Small habit, big transformation."},
        {"title": "Haven't logged yet? 🌸", "body": "No pressure, bestie — just a gentle nudge to capture today's meals."},
    ],
    "meal_midday": [
        {"title": "Lunchtime check-in 🥗", "body": "Snap a pic. Let Caloria do the counting. 📸"},
        {"title": "What's on your plate? 🍓", "body": "Log today's meal in seconds — your future self loves the consistency."},
        {"title": "Quick one, bestie 💗", "body": "A 10-second meal log keeps your journey glowing. You've got this."},
    ],
    "meal_evening": [
        {"title": "Evening check-in 🌙", "body": "How did today feel? A quick log keeps your streak and your glow alive."},
        {"title": "Before you wind down 💫", "body": "Log your day in a few taps — small habits, big transformation."},
        {"title": "One soft reminder 🌸", "body": "Haven't logged today yet? No pressure — just a gentle nudge from your wellness bestie."},
    ],
    "meal_dinner": [
        {"title": "Dinnertime check-in 🍝", "body": "Don't forget to log your dinner — you're so close to a full day tracked."},
        {"title": "Last meal of the day? 🌙", "body": "A quick dinner log completes today's diary. Proud of your consistency, bestie."},
    ],
    # ---- Hydration ------------------------------------------------------------
    "hydration": [
        {"title": "Hydration check! 💧", "body": "Time for a glass of water, gorgeous. Your body will thank you."},
        {"title": "Water break? 💗", "body": "A little sip goes a long way. Staying hydrated is self-care too."},
        {"title": "Stay hydrated, bestie 🫧", "body": "Reach for your water bottle — hydration keeps your glow going all day."},
        {"title": "Sip, sip, glow ✨", "body": "A quick water break now keeps your energy up. You've got this."},
    ],
    # ---- AI Coach check-ins ---------------------------------------------------
    "coach_checkin": [
        {"title": "Check in with your Coach 💬", "body": "Your AI Wellness Coach has a moment for you. Ask anything, anytime."},
        {"title": "A little coach time? ✨", "body": "Review your personalized recommendations and keep your momentum going."},
        {"title": "Your coach is here 💗", "body": "How's your day going? A quick chat keeps your wellness journey on track."},
    ],
    # ---- Workout Reminders ----------------------------------------------------
    "workout_reminder": [
        {"title": "Movement time? 💪", "body": "Your workout is ready whenever you are. Let's move with intention today."},
        {"title": "Hey, strong girl 🏋️‍♀️", "body": "A little movement goes a long way. Your plan's waiting for you."},
        {"title": "Your body loves this 🌷", "body": "Even 15 minutes counts. Future You is already feeling it."},
    ],
    "workout_completed": [
        {"title": "You showed up! 💪✨", "body": "Workout done. That's strength, consistency, and self-love all in one."},
        {"title": "Proud of you 💗", "body": "You moved your body today. That's exactly how your best version is built."},
    ],
    # ---- Streaks & Achievements ----------------------------------------------
    "streak": [
        {"title": "{n}-day streak! 🔥", "body": "Your streak is growing. Small steps, big energy!"},
        {"title": "Look at you glow ✨", "body": "{n} days in a row of showing up for yourself. Iconic."},
        {"title": "Consistency queen 👑", "body": "{n}-day streak and counting. This is who you are now."},
    ],
    "streak_milestone": [
        {"title": "{n} days strong! 🎉", "body": "You hit a {n}-day milestone. That's real, lasting change — be proud."},
        {"title": "Milestone unlocked 💖", "body": "{n} days of caring for yourself. Future You is beaming."},
    ],
    "achievement": [
        {"title": "Achievement unlocked 🏆", "body": "You earned a new badge. Your consistency is paying off, bestie."},
        {"title": "New badge, who dis ✨", "body": "You just unlocked something special. Keep glowing."},
    ],
    # ---- Feature Discovery (marketing) ----------------------------------------
    "discover_scan": [
        {"title": "Have you tried this? 📸", "body": "Snap a pic of any meal and let Caloria do the counting. Magic, basically."},
        {"title": "Your new superpower ✨", "body": "AI Meal Scan counts calories & macros from a photo. Give it a try, bestie!"},
    ],
    "discover_coach": [
        {"title": "Meet your AI Coach 💬", "body": "Your AI Wellness Coach is waiting for you! Ask anything, anytime."},
        {"title": "Psst… you have a coach ✨", "body": "Your personal AI Wellness Coach is one tap away. Let's chat whenever you're ready."},
    ],
    "discover_plan": [
        {"title": "Your workout plan 🏋️‍♀️", "body": "Caloria can build you a personalized workout plan. Want to see yours?"},
        {"title": "Move your way 💪", "body": "Personalized workouts, made for you. Tap to explore your plan."},
    ],
    "incomplete_onboarding": [
        {"title": "Let's finish setting up 💗", "body": "A few quick questions unlock your personalized plan. Takes under a minute!"},
        {"title": "Almost there, bestie ✨", "body": "Finish your profile and Caloria will tailor everything just for you."},
    ],
    # ---- Subscription Retention (marketing; NEVER misleading billing) ---------
    "sub_new_subscriber": [
        {"title": "Welcome to Premium 💎", "body": "Everything's unlocked, gorgeous. Let's make the most of your wellness era."},
        {"title": "You're all in ✨", "body": "Your premium features are ready — AI Coach, Meal Scan, workouts and more. Dive in!"},
    ],
    "sub_trial": [
        {"title": "Your trial is glowing 💗", "body": "Make the most of your free days — try AI Meal Scan and your AI Coach today."},
        {"title": "Enjoying Caloria so far? ✨", "body": "Your premium features are all yours right now. Let's build a habit that lasts."},
    ],
    "sub_premium_unused": [
        {"title": "You've got premium — use it 💎", "body": "Your AI Wellness Coach and Meal Scan are ready and waiting. Let's glow."},
        {"title": "Your premium perks ✨", "body": "Snap a meal, chat with your coach, follow your plan. It's all included, bestie."},
    ],
    "sub_inactive": [
        {"title": "We saved your spot 💗", "body": "Your journey is still here, exactly where you left it. Come glow with us."},
        {"title": "Miss you, bestie 🌸", "body": "Your premium features are ready whenever you are. No pressure, just warmth."},
    ],
    # ---- Re-engagement by escalating inactivity tier (daily motivation) -------
    "reengage_24h": [
        {"title": "Hey, bestie 💭", "body": "Just a soft nudge — a quick check-in keeps your glow going. No pressure at all."},
        {"title": "Thinking of you 💗", "body": "Yesterday's a fresh page. Pop back in whenever you're ready, gorgeous."},
    ],
    "reengage_3d": [
        {"title": "Let's pick it back up 🌸", "body": "A few days off is totally okay. One tiny step today and you're right back in your era."},
        {"title": "Your routine misses you 💗", "body": "No guilt, ever. Just a warm invite to restart whenever it feels good."},
    ],
    "reengage_7d": [
        {"title": "Your journey is still here 🌱", "body": "A week away changes nothing. Future You is waiting, no pressure, just warmth."},
        {"title": "Come glow with us 💗", "body": "Your progress hasn't gone anywhere — and neither have we. Begin again whenever."},
    ],
    "reengage_14d": [
        {"title": "We saved your spot 💗", "body": "It's been a bit, and that's okay. Everything's exactly where you left it — ready when you are."},
        {"title": "A fresh start, anytime 🌷", "body": "No catching up needed. Just one gentle moment for yourself today. We're so glad you're here."},
    ],
    # ---- Behavior-flavored re-engagement (personalized) -----------------------
    "reengage_workout": [
        {"title": "Your body misses moving 💪", "body": "Even 10 minutes counts. Your workout's ready whenever you want to come back."},
        {"title": "Ready to move again? 🏋️‍♀️", "body": "You've shown up strong before — let's ease back in, no pressure, bestie."},
    ],
    "reengage_meal": [
        {"title": "Log today's meal? 🥗", "body": "You were so consistent — a quick snap today picks your rhythm right back up. 📸"},
        {"title": "A soft food check-in 🍓", "body": "No catching up needed — just log today and you're back in your flow, gorgeous."},
    ],
    "reengage_coach": [
        {"title": "Your AI Coach is here 💬", "body": "Pick up your conversation whenever you like — your coach has your back, bestie."},
        {"title": "Let's chat again ✨", "body": "Your AI Wellness Coach is one tap away whenever you're ready to continue."},
    ],
    "reengage_scan": [
        {"title": "Have you tried this yet? 📸", "body": "Snap a pic of any meal and Caloria counts it for you. The easiest way back in."},
        {"title": "Your new superpower ✨", "body": "AI Meal Scan makes tracking effortless. Give it a try whenever you're ready."},
    ],
    # ---- Positive reinforcement firsts + return -------------------------------
    "first_meal": [
        {"title": "Your first meal — logged! 🎉", "body": "That's step one of your glow-up, bestie. So proud of you already. 💗"},
        {"title": "You did it! 🥗✨", "body": "First meal in the books. This is how beautiful habits begin."},
    ],
    "first_coach": [
        {"title": "You met your Coach 💬💗", "body": "That's the start of something good. Your AI Coach is here whenever you need her."},
        {"title": "First chat, done ✨", "body": "Love that for you. Keep the conversation going anytime, bestie."},
    ],
    "welcome_back": [
        {"title": "Look who's back! 💗", "body": "So happy to see you, bestie. Your journey continues right here — let's glow."},
        {"title": "Welcome back, gorgeous ✨", "body": "No catching up needed. One small step today and you're right back in your flow."},
    ],
    # ---- Activation -----------------------------------------------------------
    "activate_first_meal": [
        {"title": "Log your first meal 🥗", "body": "Snap a pic or add it in seconds — it's the first step of your Caloria journey. 📸"},
        {"title": "Let's start tracking 💗", "body": "Your first meal log unlocks your personalized insights. Takes just a moment, bestie."},
    ],
    # ---- Trial expiration (accurate, never misleading) ------------------------
    "trial_ending": [
        {"title": "Your free trial ends soon 💗", "body": "Make the most of your last trial day — try your AI Coach and Meal Scan today!"},
        {"title": "One day left of your trial ✨", "body": "Keep your glow going — explore everything premium before your trial wraps up."},
    ],
}


def variations(trigger_key: str) -> list[dict]:
    return _VARIANTS.get(trigger_key, [])


def pick(trigger_key: str, seed: int = 0, ctx: dict | None = None) -> dict | None:
    """Return one rotated {title, body} variant for the trigger, formatted with ctx.
    None if the trigger has no copy."""
    opts = _VARIANTS.get(trigger_key)
    if not opts:
        return None
    v = dict(opts[seed % len(opts)])
    ctx = ctx or {}
    for k in ("title", "body"):
        try:
            v[k] = v[k].format(**ctx)
        except (KeyError, IndexError, ValueError):
            pass  # leave the template as-is if a key is missing
    return v
