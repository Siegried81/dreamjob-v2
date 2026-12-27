"""Groq's two size and rate limits, as the client meets them (mocked HTTP only).

What is pinned down here:

* the wait a 429 asks for is read from ``retry-after`` or from Groq's
  "try again in 33.78s" message, and honoured once every key has been refused;
* a wait above ``_RATE_LIMIT_WAIT_MAX`` (a spent daily quota) ends the call on
  that endpoint at once, unless another key frees up sooner;
* a 413 is final for that endpoint: not retried, not sent with another key,
  raised as ``RequestTooLarge`` so the caller can send less;
* the call log stores the provider's status, code and body, not only httpx's
  one-line message, which said "429 Too Many Requests" and nothing else.
"""

from __future__ import annotations

from typing import Any

import pytest
from test_llm_call_log import _Response, db  # noqa: F401 - the db fixture, used by name
from test_llm_groq_budget import ANSWER, MODELS, _Bad
from test_llm_key_rotation import _client

RATE_BODY = {"error": {
    "message": "Rate limit reached for model `openai/gpt-oss-20b` on tokens per minute "
               "(TPM): Limit 8000, Used 5465, Requested 7039. Please try again in 33.78s.",
    "type": "tokens", "code": "rate_limit_exceeded",
}}
DAY_BODY = {"error": {
    "message": "Rate limit reached for model `openai/gpt-oss-120b` on requests per day "
               "(RPD): Limit 100, Used 100, Requested 1. Please try again in 14m24s.",
    "type": "requests", "code": "rate_limit_exceeded",
}}
SIZE_BODY = {"error": {
    "message": "Request too large for model `openai/gpt-oss-20b` on tokens per minute "
               "(TPM): Limit 8000, Requested 8669, please reduce your message size.",
    "type": "tokens", "code": "rate_limit_exceeded",
}}


class _Status(_Bad):
    def __init__(self, status: int, body: dict, headers: dict | None = None) -> None:
        super().__init__(status=status, body=body, text=body["error"]["message"])
        self.headers = headers or {}


def _per_call(replies: list[_Response], seen: list[str]):
    """An ``httpx.Client`` stand-in answering from ``replies`` in order, noting the key."""

    class _Client:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

        def post(self, url: str, *, headers: dict, json: dict) -> _Response:
            seen.append(headers["Authorization"].removeprefix("Bearer "))
            return replies[min(len(seen) - 1, len(replies) - 1)]

    return _Client


@pytest.fixture(autouse=True)
def _clean_cache():
    import dreamjob.llm.client as client_mod

    client_mod.clear_response_cache()
    yield
    client_mod.clear_response_cache()


@pytest.mark.parametrize(
    ("headers", "text", "expected"),
    [
        ({"retry-after": "12"}, "", 12.0),
        ({}, "Please try again in 33.78s.", 33.78),
        ({}, "Please try again in 1m2.5s.", 62.5),
        ({}, "Please try again in 2h3m4s.", 7384.0),
        ({}, "Please try again in 450ms.", 0.45),
        ({}, "Rate limit reached.", None),
    ],
)
def test_the_wait_is_read_from_the_header_or_the_message(headers, text, expected) -> None:
    from dreamjob.llm.client import retry_after_seconds

    resp = _Status(429, {"error": {"message": text}}, headers)
    assert retry_after_seconds(resp) == expected


@pytest.mark.usefixtures("db")
def test_every_key_rate_limited_waits_for_the_window_groq_names(monkeypatch) -> None:
    import dreamjob.llm.client as client_mod

    seen: list[str] = []
    slept: list[float] = []
    limited = _Status(429, RATE_BODY)
    monkeypatch.setattr(
        client_mod.httpx, "Client", _per_call([limited, limited, _Response(ANSWER)], seen)
    )
    monkeypatch.setattr(client_mod.time, "sleep", slept.append)
    monkeypatch.setattr(client_mod.time, "monotonic", lambda: 10.0 * len(seen))

    result = _client(**MODELS, deepseek_api_key_2="k2").complete(
        "classify.employer_kind", "s", "u", retries=2
    )

    assert result.text == '{"ok": true}'
    assert seen == ["k1", "k2", "k1"]
    # Not the 2 s backoff, and less the 10 s the second key took to answer.
    assert slept == [pytest.approx(23.78)]


@pytest.mark.usefixtures("db")
def test_a_spent_daily_quota_fails_at_once(monkeypatch) -> None:
    import dreamjob.llm.client as client_mod
    from dreamjob.llm.client import LLMError

    seen: list[str] = []
    slept: list[float] = []
    monkeypatch.setattr(client_mod.httpx, "Client", _per_call([_Status(429, DAY_BODY)], seen))
    monkeypatch.setattr(client_mod.time, "sleep", slept.append)

    with pytest.raises(LLMError, match=r"864s.*status=429.*requests per day"):
        _client(**MODELS, deepseek_api_key_2="k2").complete(
            "classify.employer_kind", "s", "u", retries=2
        )

    assert seen == ["k1", "k2"], "every key is tried once, then no retry"
    assert slept == []


@pytest.mark.usefixtures("db")
def test_a_key_not_tried_yet_is_used_before_giving_up(monkeypatch) -> None:
    """The doubled try can spend k1's daily quota before k2 was ever called."""
    import dreamjob.llm.client as client_mod

    seen: list[str] = []
    slept: list[float] = []
    budget = _Status(400, {"error": {"message": "x", "code": client_mod._BUDGET_ERROR_CODE}})
    spent = _Status(429, DAY_BODY)
    replies = [budget, spent, spent, _Response(ANSWER)]
    monkeypatch.setattr(client_mod.httpx, "Client", _per_call(replies, seen))
    monkeypatch.setattr(client_mod.time, "sleep", slept.append)

    _client(**MODELS, deepseek_api_key_2="k2").complete(
        "classify.employer_kind", "s", "u", retries=2
    )

    assert seen == ["k1", "k1", "k1", "k2"]
    assert slept == [2], "the short backoff, not k1's 14 minutes"


NO_DELAY_BODY = {"error": {"message": "Rate limit reached.", "code": "rate_limit_exceeded"}}


@pytest.mark.parametrize(
    ("bodies", "waited"),
    [((RATE_BODY, NO_DELAY_BODY), 33.78), ((NO_DELAY_BODY, RATE_BODY), 33.78),
     ((DAY_BODY, NO_DELAY_BODY), 2)],
)
def test_a_key_that_names_no_delay_does_not_hide_the_one_that_does(
    monkeypatch, bodies, waited
) -> None:
    import dreamjob.llm.client as client_mod

    slept: list[float] = []
    replies = [*(_Status(429, body) for body in bodies), _Response(ANSWER)]
    monkeypatch.setattr(client_mod.httpx, "Client", _per_call(replies, []))
    monkeypatch.setattr(client_mod.time, "sleep", slept.append)

    _client(**MODELS, deepseek_api_key_2="k2").complete(
        "classify.employer_kind", "s", "u", retries=1
    )

    assert slept == [pytest.approx(waited, abs=0.5)]


@pytest.mark.parametrize("order", [(RATE_BODY, DAY_BODY), (DAY_BODY, RATE_BODY)])
def test_the_key_that_frees_up_first_sets_the_wait(monkeypatch, order) -> None:
    import dreamjob.llm.client as client_mod

    slept: list[float] = []
    replies = [*(_Status(429, body) for body in order), _Response(ANSWER)]
    monkeypatch.setattr(client_mod.httpx, "Client", _per_call(replies, []))
    monkeypatch.setattr(client_mod.time, "sleep", slept.append)

    result = _client(**MODELS, deepseek_api_key_2="k2").complete(
        "classify.employer_kind", "s", "u", retries=1
    )

    assert result.text == '{"ok": true}'
    assert slept == [pytest.approx(33.78, abs=0.5)]


@pytest.mark.usefixtures("db")
def test_a_spent_daily_quota_goes_straight_to_the_fallback(monkeypatch) -> None:
    import dreamjob.llm.client as client_mod

    seen: list[str] = []
    slept: list[float] = []
    monkeypatch.setattr(
        client_mod.httpx, "Client", _per_call([_Status(429, DAY_BODY), _Response(ANSWER)], seen)
    )
    monkeypatch.setattr(client_mod.time, "sleep", slept.append)

    client = _client(**MODELS)
    monkeypatch.setattr(
        client, "_fallback_endpoint",
        lambda *_a: ("https://paid.example/v1", ["paid"], "m", "fallback"),
    )
    result = client.complete("classify.employer_kind", "s", "u", retries=2)

    assert result.provider == "fallback"
    assert seen == ["k1", "paid"]
    assert slept == []


@pytest.mark.usefixtures("db")
def test_a_413_is_raised_at_once_as_request_too_large(monkeypatch) -> None:
    import dreamjob.llm.client as client_mod
    from dreamjob.llm.client import RequestTooLarge

    seen: list[str] = []
    slept: list[float] = []
    monkeypatch.setattr(client_mod.httpx, "Client", _per_call([_Status(413, SIZE_BODY)], seen))
    monkeypatch.setattr(client_mod.time, "sleep", slept.append)

    with pytest.raises(RequestTooLarge, match="Requested 8669"):
        _client(**MODELS, deepseek_api_key_2="k2").complete(
            "classify.employer_kind", "s", "u", retries=2
        )

    assert seen == ["k1"], "another key or another try gets the same refusal"
    assert slept == []


@pytest.mark.usefixtures("db")
def test_the_call_log_keeps_the_providers_status_code_and_message(monkeypatch) -> None:
    import dreamjob.llm.client as client_mod
    from dreamjob.db.connection import query_one
    from dreamjob.llm.client import LLMError

    monkeypatch.setattr(client_mod.httpx, "Client", _per_call([_Status(429, RATE_BODY)], []))
    monkeypatch.setattr(client_mod.time, "sleep", lambda _s: None)

    with pytest.raises(LLMError):
        _client(**MODELS).complete("classify.employer_kind", "s", "u", retries=0)

    row = query_one("SELECT status, error FROM llm_call ORDER BY created_at DESC, id DESC LIMIT 1")
    assert row["status"] == "error"
    assert "status=429" in row["error"]
    assert "code=rate_limit_exceeded" in row["error"]
    assert "try again in 33.78s" in row["error"]
    assert "k1" not in row["error"] and "Bearer" not in row["error"]
