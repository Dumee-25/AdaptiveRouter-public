"""Reading a whole answer inside the gateway, for the callers that are not applications.

Tenax Lab scores or shows an answer, and live shadow compares two; neither relays one.
The text is returned to the caller in memory: nothing here writes or logs it.
"""

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

import anyio

from app.execution import attempts, stream
from app.providers.base import ProviderError

logger = logging.getLogger("tenax.gateway.collect")


def _first_choice(payload: Mapping[str, Any], part: str) -> str | None:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get(part)
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) else None


def message_text(payload: Mapping[str, Any]) -> str | None:
    """The answer's text in a chat completion, or None if it has none."""
    return _first_choice(payload, "message")


def delta_text(payload: Mapping[str, Any]) -> str:
    return _first_choice(payload, "delta") or ""


class _TooLong(Exception):
    pass


async def drain(
    opened: attempts.InFlightStream, *, max_seconds: float
) -> tuple[stream.StreamOutcome, str]:
    """Read a stream to its end, keeping its text and usage (never written anywhere)."""
    outcome = stream.StreamOutcome()
    parts: list[str] = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_seconds
    pending: Any = opened.first
    try:
        while True:
            if pending is None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise _TooLong
                try:
                    async with asyncio.timeout(remaining):
                        pending = await anext(opened.events)
                except StopAsyncIteration:
                    break
                except TimeoutError as exc:
                    raise _TooLong from exc
            chunk, pending = pending, None
            outcome.chunks += 1
            if chunk.usage is not None:
                outcome.usage = chunk.usage
            parts.append(delta_text(chunk.payload))
        outcome.completed = True
    except ProviderError as exc:
        outcome.failure = exc.detail
    except _TooLong:
        outcome.failure = stream.TOO_LONG_FAILURE
    finally:
        with anyio.CancelScope(shield=True):
            aclose = getattr(opened.events, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:  # cleanup must never mask the outcome
                    logger.warning("closing a collected stream failed", exc_info=True)
    return outcome, "".join(parts)
