"""Model-call helper for the generators (CR-409, NFR-104).

``generate.cv``, ``generate.email``, ``generate.motivation`` and
``generate.briefing`` are routed to the strong model by ``llm/client.py``, and
for DeepSeek that is the *reasoning* model.  Its reasoning tokens are charged
against the same ``max_tokens`` ceiling as its answer, so a long document
prompt can consume the whole allowance thinking and return an empty message -
a success at the HTTP level and nothing at all at ours.

Rather than paper over that with an ever-larger ceiling, a call that comes back
empty or unparseable is retried once against the chat model.  These are writing
tasks over material that has already been assembled; the chat model does them
well, and a degraded document beats a failed run (NFR-104).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from dreamjob.llm.client import LLMClient, LLMError, RequestTooLarge, TruncatedResponse

log = logging.getLogger(__name__)

#: DeepSeek's ceiling for a single completion.
MAX_OUTPUT_TOKENS = 8000

#: What a retry after a 413 leaves free: the prompt is only estimated, at four
#: characters a token, and the provider can count several hundred more.
CEILING_MARGIN_TOKENS = 800
#: Below this an answer would be cut off, so the retry is not worth making.
MIN_OUTPUT_TOKENS = 1500

#: Messages that mean "the strong model gave us nothing usable", so the task is
#: worth retrying on the chat model.  ``complete`` raises "empty answer" (the
#: string this list used to miss, making the empty-response fallback dead);
#: ``parse_json`` raises "could not parse json".
_DEGRADABLE = ("empty answer", "empty llm response", "could not parse json")


#: The app's own workings on an opening: long, and nothing to write from.
_INTERNAL_FIELDS = ("score_detail", "dream_fit_detail", "comp_sources", "rationale")


def opening_blob(inputs: dict[str, Any]) -> str:
    """The opening as a prompt reads it: the advert once, no score workings, ids or blanks."""

    def told(row: dict[str, Any] | None) -> dict[str, Any]:
        return {
            k: v
            for k, v in (row or {}).items()
            if k not in _INTERNAL_FIELDS and k != "id" and not k.endswith("_id")
            and v not in (None, "", [], {})
        }

    opening = told(inputs.get("opportunity"))
    vacancy = {k: v for k, v in told(inputs.get("vacancy")).items() if v != opening.get(k)}
    return json.dumps(
        {"opportunity": opening, "vacancy": vacancy}, ensure_ascii=False, default=str
    )[:15_000]


def complete_json(llm: LLMClient, task: str, system: str, user: str, **kwargs: Any) -> Any:
    """``LLMClient.complete_json`` with the reasoning-budget fallback."""
    kwargs.setdefault("max_tokens", MAX_OUTPUT_TOKENS)
    try:
        return llm.complete_json(task, system, user, **kwargs)
    except RequestTooLarge:
        # Groq counts the prompt plus a share of ``max_tokens`` that varies from
        # one request to the next, so only its refusal says the total is too big.
        ceiling = llm.request_token_ceiling(task)
        fenced = sum(len(str(text)) for text in (kwargs.get("untrusted") or {}).values())
        prompt = (len(system) + len(user) + fenced) // 4
        room = (ceiling or 0) - prompt - CEILING_MARGIN_TOKENS
        if not MIN_OUTPUT_TOKENS <= room < kwargs["max_tokens"]:
            raise
        log.info("Task %s was too large for the provider; retrying with a shorter answer", task)
        # Through this function again: a short answer is the one most likely to be
        # cut off, and the fallbacks below have to catch that too.
        kwargs["max_tokens"] = room
        return complete_json(llm, task, system, user, **kwargs)
    except TruncatedResponse:
        # The reasoning model spent the whole ceiling thinking and returned
        # nothing, or stopped mid-JSON.  That is exactly the case this module
        # exists for, and it is named by its own exception class now, so it no
        # longer has to be recognised from the wording of a message.  Raising
        # the ceiling would only buy a longer think; the chat model does not
        # reason against the same budget, so the task is routed to it instead.
        log.info("Task %s was cut off at its token budget; retrying on the chat model", task)
        kwargs["prefer_strong"] = False
        return llm.complete_json(task, system, user, **kwargs)
    except LLMError as exc:
        message = str(exc).lower()
        if not any(reason in message for reason in _DEGRADABLE):
            raise
        log.info("Task %s returned nothing usable from the strong model; retrying cheap", task)
        kwargs["prefer_strong"] = False
        return llm.complete_json(task, system, user, **kwargs)
