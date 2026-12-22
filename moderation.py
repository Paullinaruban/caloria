"""moderation.py — automated text & image moderation (App Store Guideline 1.2).

Runs BEFORE community posts, comments and uploaded images are published, using the
OpenAI Moderation API (`/moderations`, model `omni-moderation-latest`) which scores
BOTH text and images for hate, harassment, threats, sexual, self-harm, violence and
illicit content. A small local keyword screen runs first so the most severe content
(slurs / explicit threats) is blocked even if the API is unreachable.

Reliability policy: on a transient API/network error the check FAILS OPEN by default
(the community keeps working) but the failure is logged; set MODERATION_FAIL_CLOSED=
true to reject instead. Content that the API positively flags is ALWAYS rejected.
"""
import json
import socket
import ssl
import time
import urllib.error
import urllib.request

import config

MODEL = "omni-moderation-latest"

# OpenAI moderation categories that block publication outright.
_BLOCK = {
    "sexual", "sexual/minors", "harassment", "harassment/threatening",
    "hate", "hate/threatening", "violence", "violence/graphic",
    "self-harm", "self-harm/intent", "self-harm/instructions",
    "illicit", "illicit/violent",
}

# Human-readable reasons shown to the user (grouped, no raw category slugs).
_REASON = {
    "sexual": "sexual content", "sexual/minors": "sexual content involving minors",
    "harassment": "harassment", "harassment/threatening": "threats or harassment",
    "hate": "hate speech", "hate/threatening": "hateful threats",
    "violence": "violent content", "violence/graphic": "graphic violence",
    "self-harm": "self-harm content", "self-harm/intent": "self-harm content",
    "self-harm/instructions": "self-harm content", "illicit": "illegal activity",
    "illicit/violent": "illegal or violent activity",
}

# Last-resort local screen for unambiguous slurs / explicit threats (kept short and
# conservative to avoid false positives; the API does the real work).
_HARD_TERMS = (
    "kill yourself", "kys ", "go die", "i will kill you", "i'll kill you",
    "rape you", "child porn", "cp porn",
)


class ModerationError(RuntimeError):
    pass


def _fail_closed() -> bool:
    return bool(getattr(config, "MODERATION_FAIL_CLOSED", False))


def _result(allowed: bool, reason=None, categories=None, source="api", error=None) -> dict:
    return {"allowed": allowed, "reason": reason, "categories": categories or [],
            "source": source, "error": error}


def _local_block(text: str) -> bool:
    low = " " + (text or "").lower() + " "
    return any(term in low for term in _HARD_TERMS)


def _request(inputs: list) -> dict:
    payload = {"model": MODEL, "input": inputs}
    req = urllib.request.Request(
        f"{config.OPENAI_BASE_URL}/moderations",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {config.OPENAI_API_KEY}",
                 "Content-Type": "application/json"},
        method="POST",
    )
    timeout = getattr(config, "OPENAI_TIMEOUT", 30)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check(text: str = "", image_data_url: str = "") -> dict:
    """Moderate text and/or one image. Returns:
      {allowed: bool, reason: str|None, categories: [str], source, error}
    `reason` is a user-facing sentence when allowed is False."""
    text = (text or "").strip()

    # 1) Local hard screen (immediate, offline).
    if _local_block(text):
        return _result(False, "This content was blocked for threats or abusive "
                       "language. Please revise it and try again.",
                       ["harassment/threatening"], source="local")

    inputs = []
    if text:
        inputs.append({"type": "text", "text": text[:4000]})
    if image_data_url and isinstance(image_data_url, str) and image_data_url.startswith("data:image"):
        inputs.append({"type": "image_url", "image_url": {"url": image_data_url}})
    if not inputs:
        return _result(True)

    # 2) API moderation.
    if not config.openai_ready():
        # Cannot verify — fail open unless configured otherwise.
        return _result(not _fail_closed(), source="unconfigured",
                       error="OPENAI_API_KEY not set")
    try:
        body = _request(inputs)
    except (urllib.error.HTTPError, urllib.error.URLError, ssl.SSLError,
            socket.timeout, OSError, ValueError) as e:
        print(f"[caloria][moderation] API error (fail-{'closed' if _fail_closed() else 'open'}): {e}")
        return _result(not _fail_closed(), source="error", error=str(e)[:200])

    flagged = set()
    for res in body.get("results", []):
        if not res.get("flagged"):
            continue
        for cat, is_flagged in (res.get("categories") or {}).items():
            if is_flagged and cat in _BLOCK:
                flagged.add(cat)
    if flagged:
        human = ", ".join(sorted({_REASON.get(c, c) for c in flagged}))
        return _result(False,
                       f"This content can’t be posted — it was flagged for {human}. "
                       "Please edit it to follow the Community Guidelines and try again.",
                       sorted(flagged))
    return _result(True)


def check_text(text: str) -> dict:
    return check(text=text)


def check_image(image_data_url: str) -> dict:
    return check(image_data_url=image_data_url)
