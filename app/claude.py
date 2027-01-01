"""Claude (the Anthropic API) for the optional "Help us pick" box on the dashboard.

Off unless ANTHROPIC_API_KEY is set; the app is complete without it. ANTHROPIC_BASE_URL can point at a gateway
that holds the real key and enforces a budget; the key set here is then only that gateway's token for this app.

What is sent: the titles on the list (name, year, genres, runtime, overview), the scores of the people watching
as bare numbers, and what the person typed. No names, e-mail addresses or account details.

After a failure Claude is skipped for a few minutes, so a dead network or a spent budget costs one wait, not
one per click.
"""

import json
import logging
import threading
import time

import anthropic

from .config import get_settings

log = logging.getLogger("watch-party.claude")

MAX_TOKENS = 16000
SKIP_SHORT = 5 * 60  # network trouble, overload, rate limit, server errors
SKIP_LONG = 30 * 60  # the key is refused or the budget is spent: retrying soon can't help


class Unavailable(Exception):
    """Claude couldn't answer this time. The message is safe to show to a signed-in person."""


_lock = threading.Lock()
_state = {"skip_until": 0.0, "day": "", "used": 0}


def configured() -> bool:
    return bool(get_settings().anthropic_api_key)


def reset() -> None:
    with _lock:
        _state.update(skip_until=0.0, day="", used=0)


def _fail(shown: str, detail: str, pause: int) -> Unavailable:
    log.warning("Claude: %s", detail)
    if pause:
        with _lock:
            _state["skip_until"] = time.monotonic() + pause
    return Unavailable(shown)


def _client() -> anthropic.Anthropic:
    s = get_settings()
    return anthropic.Anthropic(api_key=s.anthropic_api_key, base_url=s.anthropic_base_url or None,
                               timeout=float(s.claude_timeout), max_retries=1)


def _count_today() -> None:
    """A ceiling on requests per day for the whole app, so a stuck button can't run up a bill."""
    limit = get_settings().claude_daily_limit
    today = time.strftime("%Y-%m-%d")
    with _lock:
        if _state["day"] != today:
            _state["day"], _state["used"] = today, 0
        if limit and _state["used"] >= limit:
            raise Unavailable("That's enough picks for today. The ranked list below still works.")
        _state["used"] += 1


def ask(system: str, user: str, schema: dict) -> dict:
    """One structured question. Returns the reply object or raises Unavailable."""
    s = get_settings()
    busy = "The pick helper isn't available right now. The ranked list below still works."
    if not configured():
        raise Unavailable(busy)
    if time.monotonic() < _state["skip_until"]:
        raise Unavailable(busy)
    _count_today()
    try:
        resp = _client().messages.create(
            model=s.claude_model, max_tokens=MAX_TOKENS, system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"format": {"type": "json_schema", "schema": schema}})
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
        raise _fail(busy, f"the key was refused ({e.status_code})", SKIP_LONG) from e
    except anthropic.PaymentRequiredError as e:  # 402: no credit left, or the gateway's budget is spent
        raise _fail(busy, f"the budget is spent: {e.message}", SKIP_LONG) from e
    except anthropic.BadRequestError as e:  # our request is wrong: a pause wouldn't fix it
        raise _fail(busy, f"request rejected: {e.message}", 0) from e
    except anthropic.RateLimitError as e:
        raise _fail(busy, "rate limited", SKIP_SHORT) from e
    except anthropic.APIStatusError as e:
        raise _fail(busy, f"answered {e.status_code}", SKIP_SHORT) from e
    except anthropic.APIConnectionError as e:  # includes time-outs
        raise _fail(busy, f"can't be reached: {e}", SKIP_SHORT) from e
    if resp.stop_reason == "refusal":
        raise _fail("The pick helper wouldn't answer that one. Try different words.", "declined the request", 0)
    if resp.stop_reason == "max_tokens":
        raise _fail(busy, "reply cut off", 0)
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        raw = json.loads(text)
    except ValueError as e:
        raise _fail(busy, f"reply wasn't valid JSON: {e}", 0) from e
    if not isinstance(raw, dict):
        raise _fail(busy, "reply wasn't an object", 0)
    return raw
