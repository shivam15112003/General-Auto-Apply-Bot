#!/usr/bin/env python3
"""
Telegram Human-in-the-Loop — live phone resolve for stuck jobs.

OPT-IN module. When enabled, every STUCK job pings your Telegram with:
  - Screenshot of the page
  - URL + company + title
  - The specific question that's blocking (essay / login / etc.)

You reply with the answer, "skip", or just don't reply. After
TELEGRAM_HITL_TIMEOUT seconds (default 300 = 5 min) of no response,
the job falls through to pending_jobs.json as usual.

100% FREE setup:
  1. Talk to @BotFather on Telegram, run /newbot, get the bot TOKEN.
  2. Send any message to your new bot to start a chat. Find your CHAT_ID
     via https://api.telegram.org/bot<TOKEN>/getUpdates (look for "chat.id").
  3. Set environment variables:
        TELEGRAM_HITL=1
        TELEGRAM_BOT_TOKEN=<token>
        TELEGRAM_CHAT_ID=<chat-id>
        TELEGRAM_HITL_TIMEOUT=300        (optional, seconds)
  4. Run the bot. On STUCK, you'll get a Telegram message — reply with
     the answer or "skip".

No new pip deps — pure stdlib HTTP via urllib.request.

This is the architectural bridge to *effective* 99%+ success — code can
get you to ~98%; HITL closes the final gap. Trade-off: you may get
pinged at 3am. Set TELEGRAM_HITL=0 to disable while you sleep, and
re-enable in the morning to triage live as the bot keeps running.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
import urllib.parse
from typing import Any


def _enabled() -> bool:
    if os.environ.get("TELEGRAM_HITL", "").strip().lower() in ("1", "true", "yes"):
        return bool(_token()) and bool(_chat_id())
    return False


def _token() -> str:
    return (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()


def _chat_id() -> str:
    return (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()


def _timeout() -> int:
    try:
        return max(30, int(os.environ.get("TELEGRAM_HITL_TIMEOUT", "300")))
    except Exception:
        return 300


def _api(method: str) -> str:
    return f"https://api.telegram.org/bot{_token()}/{method}"


def _post(method: str, *, data: dict | None = None, files: dict | None = None,
          timeout: int = 30) -> dict:
    """Minimal multipart POST when files=present, otherwise application/x-www-form-urlencoded."""
    url = _api(method)
    try:
        if files:
            boundary = "------------------------" + str(int(time.time() * 1000))
            body_parts: list[bytes] = []
            for k, v in (data or {}).items():
                body_parts.append(f"--{boundary}\r\n".encode())
                body_parts.append(
                    f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode())
                body_parts.append(str(v).encode("utf-8"))
                body_parts.append(b"\r\n")
            for k, (fname, fbytes, ctype) in files.items():
                body_parts.append(f"--{boundary}\r\n".encode())
                body_parts.append(
                    f'Content-Disposition: form-data; name="{k}"; '
                    f'filename="{fname}"\r\n'.encode())
                body_parts.append(f"Content-Type: {ctype}\r\n\r\n".encode())
                body_parts.append(fbytes)
                body_parts.append(b"\r\n")
            body_parts.append(f"--{boundary}--\r\n".encode())
            body = b"".join(body_parts)
            req = urllib.request.Request(
                url, data=body, method="POST",
                headers={"Content-Type":
                         f"multipart/form-data; boundary={boundary}"})
        else:
            body = urllib.parse.urlencode(data or {}).encode("utf-8")
            req = urllib.request.Request(url, data=body, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def send_text(text: str) -> bool:
    """Send a plain text message to the configured chat."""
    if not _enabled():
        return False
    r = _post("sendMessage", data={
        "chat_id": _chat_id(),
        "text": text[:4000],
        "parse_mode": "HTML",
    })
    return bool(r.get("ok"))


def send_photo_with_caption(image_path: str, caption: str) -> int:
    """Send a screenshot + caption. Returns the Telegram message_id (used
    later as the reply-anchor when polling for the user's response), or 0
    on failure."""
    if not _enabled():
        return 0
    if not os.path.isfile(image_path):
        return 0
    try:
        with open(image_path, "rb") as f:
            data = f.read()
    except Exception:
        return 0
    r = _post(
        "sendPhoto",
        data={
            "chat_id": _chat_id(),
            "caption": caption[:1024],
            "parse_mode": "HTML",
        },
        files={"photo": (os.path.basename(image_path), data, "image/png")},
        timeout=60,
    )
    if not r.get("ok"):
        return 0
    return int(r.get("result", {}).get("message_id", 0))


def _last_update_id_file() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "others", ".tg_last_update_id")


def _read_last_update_id() -> int:
    try:
        with open(_last_update_id_file(), "r", encoding="utf-8") as f:
            return int(f.read().strip() or 0)
    except Exception:
        return 0


def _write_last_update_id(uid: int) -> None:
    try:
        with open(_last_update_id_file(), "w", encoding="utf-8") as f:
            f.write(str(uid))
    except Exception:
        pass


def poll_for_reply(after_message_id: int, *,
                    timeout_seconds: int | None = None,
                    poll_interval: float = 3.0) -> str | None:
    """Long-poll Telegram for the user's reply to the photo we just sent.

    Returns the reply text, or None on timeout. "skip" / "x" / "/skip"
    are normalised to empty string so the caller can distinguish
    "user said skip" from "no reply"."""
    if not _enabled():
        return None
    deadline = time.time() + (timeout_seconds if timeout_seconds is not None
                              else _timeout())
    last_id = _read_last_update_id()
    while time.time() < deadline:
        try:
            r = _post("getUpdates", data={
                "offset": last_id + 1,
                "timeout": int(min(25, max(1, deadline - time.time()))),
                "allowed_updates": json.dumps(["message"]),
            }, timeout=30)
        except Exception:
            time.sleep(poll_interval)
            continue
        if not r.get("ok"):
            time.sleep(poll_interval)
            continue
        for update in r.get("result", []) or []:
            uid = int(update.get("update_id") or 0)
            if uid > last_id:
                last_id = uid
                _write_last_update_id(last_id)
            msg = update.get("message") or {}
            if str(msg.get("chat", {}).get("id", "")) != _chat_id():
                continue
            # If the user replied to a specific photo we sent, accept that.
            # Otherwise accept any plain message arriving after we sent the
            # photo (most users won't long-press to reply on mobile).
            reply_to = msg.get("reply_to_message", {}) or {}
            if (after_message_id
                    and reply_to
                    and reply_to.get("message_id") != after_message_id):
                continue
            text = (msg.get("text") or "").strip()
            if not text:
                continue
            low = text.lower()
            if low in ("skip", "x", "/skip", "no", "none"):
                return ""
            return text[:2000]
        time.sleep(poll_interval)
    return None


def request_human_resolution(*, screenshot_path: str, company: str,
                              title: str, url: str, question: str,
                              reason: str = "") -> str | None:
    """Send a stuck-job notification to Telegram and wait for the user's
    reply. Returns the user's answer (str), "" if the user said skip,
    or None if no reply within the timeout (caller falls back to pending).

    Free; uses Telegram Bot API (no API key cost; rate limit: 30 msgs/sec
    per bot, more than enough for a single user's overnight queue)."""
    if not _enabled():
        return None
    caption = (
        f"<b>STUCK</b> — {(company or 'unknown')[:60]}\n"
        f"<i>{(title or '')[:80]}</i>\n"
        f"reason: <code>{(reason or 'unknown')[:30]}</code>\n\n"
        f"<b>Question:</b>\n{(question or '(see screenshot)')[:300]}\n\n"
        f"<a href=\"{url[:300]}\">open in browser</a>\n\n"
        f"Reply with the answer, or <b>skip</b> to defer to morning triage."
    )
    mid = send_photo_with_caption(screenshot_path, caption)
    if not mid:
        return None
    return poll_for_reply(mid)


def request_confidence_check(*, question: str, guess: str,
                              company: str = "", title: str = "",
                              timeout_s: int | None = None) -> str | None:
    """Lighter Telegram round-trip for low-confidence Gemini answers.

    Used when the answer cascade returns a value but Gemini flagged its
    confidence as 'low' on a sensitive field (visa, salary, custom essay).
    Sends a SHORT text message — no screenshot — so it stays cheap.

    Returns:
      - the user's reply if they confirm/override within `timeout_s`
        (default = 30s; configurable via env TELEGRAM_CONFIDENCE_TIMEOUT)
      - "" if the user replied "ok" / "yes" / "confirm" / the literal guess
        (caller proceeds with `guess`)
      - None on timeout / disabled (caller proceeds with `guess` anyway —
        low confidence is still better than blocking)
    """
    if not _enabled():
        return None
    if os.environ.get("AUTO_APPLY_NO_TG_CONFIDENCE_BRIDGE", "").strip().lower() in (
            "1", "true", "yes"):
        return None
    try:
        timeout = int(timeout_s or os.environ.get(
            "TELEGRAM_CONFIDENCE_TIMEOUT", "30"))
    except Exception:
        timeout = 30
    label = f"{(company or 'unknown')[:40]} — {(title or '')[:40]}" if company or title else ""
    text = (
        f"<b>LOW CONFIDENCE</b> {label}\n\n"
        f"<b>Question:</b>\n{(question or '?')[:300]}\n\n"
        f"<b>My guess:</b> <code>{(guess or '?')[:150]}</code>\n\n"
        f"Reply with the correct answer, <b>ok</b> to confirm my guess, "
        f"or do nothing (auto-confirm in {timeout}s)."
    )
    if not send_text(text):
        return None
    # Reuse poll_for_reply infrastructure — needs a "since this message id"
    # anchor. We don't have the message id from send_text directly, so we
    # rely on the last update id which is updated after every message.
    try:
        from urllib.request import urlopen, Request
        import json as _json
        # Best-effort lookup of the most recent outbound message id from
        # getUpdates is unreliable; instead poll for any message arriving
        # AFTER `now`. poll_for_reply already handles this when given a
        # high "after_message_id" — we pass 0 and rely on the last-update-
        # id file to advance past stale messages.
        reply = poll_for_reply(0, timeout_s=timeout)
    except Exception:
        return None
    if reply is None:
        return None
    r_low = reply.strip().lower()
    if r_low in ("ok", "yes", "y", "confirm", "good", "correct", guess.lower().strip()):
        return ""  # confirmed
    return reply.strip()


def self_test() -> bool:
    """Send a `Telegram HITL connected.` ping. Used by overnight_runner
    to verify the integration is wired."""
    if not _enabled():
        print("[telegram] disabled (set TELEGRAM_HITL=1 + token + chat_id)")
        return False
    ok = send_text("✅ Telegram HITL connected. You'll get a notification "
                   "for each stuck job during the overnight run.")
    print(f"[telegram] self-test {'OK' if ok else 'FAILED'}")
    return ok


if __name__ == "__main__":
    self_test()
