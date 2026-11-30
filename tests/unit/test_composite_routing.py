"""The composite runs on the local model first and on the cloud second.

On Groq's free tier a request counts prompt plus ``max_tokens`` against 8,000
tokens a minute. The composite asked for ``max_tokens=48_000`` there, so every
synthesis was refused with a 413 and fell back to the structural assembly,
whatever the user clicked. These tests pin the order of the two attempts and
the budget the cloud attempt asks for.
"""

from __future__ import annotations

import pytest
from dreamjob.llm.client import GROQ_FREE_TIER_TPM, LLMClient, LLMError
from dreamjob.pipeline import composite


class _FakeLLM:
    """Records each attempt; ``local`` and ``cloud`` say what each side answers."""

    def __init__(
        self, local: object, cloud: object, ceiling: int | None, kept_local: bool = False
    ) -> None:
        self.answers = {"local": local, "cloud": cloud}
        self.ceiling = ceiling
        self.kept_local = kept_local
        self.calls: list[dict] = []

    def complete_json(self, task: str, **kw: object) -> object:
        side = "local" if kw.get("local") else "cloud"
        self.calls.append({"side": side, "max_tokens": kw["max_tokens"]})
        answer = self.answers[side]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def request_token_ceiling(self, task: str) -> int | None:
        return self.ceiling

    def routes_locally(self, task: str) -> bool:
        return self.kept_local


def _run(llm: _FakeLLM, profile_chars: int = 4_000) -> tuple[object, str, str]:
    return composite._complete(
        llm,  # type: ignore[arg-type]
        system="s" * 2_000,
        user="u" * 1_000,
        untrusted={"profile": "p" * profile_chars},
        entity_id="v1",
        prompt_name="composite_profile",
        prompt_version="1",
    )


def test_the_local_model_answers_first_with_the_full_budget() -> None:
    llm = _FakeLLM(local={"narrative": "x"}, cloud=AssertionError("not reached"), ceiling=8_000)
    data, route, reason = _run(llm)
    assert (data, route, reason) == ({"narrative": "x"}, "local", "")
    assert llm.calls == [{"side": "local", "max_tokens": composite.COMPOSITE_MAX_TOKENS}]


def test_a_missing_local_model_falls_back_to_a_request_that_fits_groq() -> None:
    llm = _FakeLLM(
        local=LLMError("No local model is configured"), cloud={"narrative": "y"}, ceiling=8_000
    )
    data, route, _ = _run(llm)
    assert route == "cloud" and data == {"narrative": "y"}
    cloud = llm.calls[1]
    prompt_tokens = (2_000 + 1_000 + 4_000) // 4
    assert cloud["max_tokens"] == 8_000 - prompt_tokens - composite.CEILING_MARGIN_TOKENS
    # The request that was refused with a 413 asked for 48,000 on its own.
    assert prompt_tokens + cloud["max_tokens"] <= GROQ_FREE_TIER_TPM


def test_an_endpoint_without_a_ceiling_keeps_the_full_budget() -> None:
    llm = _FakeLLM(local=LLMError("down"), cloud={"narrative": "z"}, ceiling=None)
    _run(llm)
    assert llm.calls[1]["max_tokens"] == composite.COMPOSITE_MAX_TOKENS


def test_a_prompt_too_big_for_the_ceiling_is_not_sent() -> None:
    # A 413 fails the same way on every retry, so the call is not made and the
    # reason says why, instead of "re-synthesise to try again".
    llm = _FakeLLM(local=LLMError("down"), cloud=AssertionError("not sent"), ceiling=8_000)
    data, route, reason = _run(llm, profile_chars=24_000)
    assert data is None and route == ""
    assert [c["side"] for c in llm.calls] == ["local"]
    assert "8,000-token limit" in reason
    assert reason.startswith("local model: down")


def test_both_failing_names_both_reasons() -> None:
    llm = _FakeLLM(local=LLMError("connection refused"), cloud=LLMError("HTTP 500"), ceiling=None)
    data, _, reason = _run(llm)
    assert data is None
    assert "local model: connection refused" in reason and "cloud: HTTP 500" in reason


def test_the_ceiling_is_groqs_only_on_groq(monkeypatch: pytest.MonkeyPatch) -> None:
    client = LLMClient()
    monkeypatch.setattr(client, "route", lambda task, prefer_strong=None: (
        "https://api.groq.com/openai/v1", "k", "openai/gpt-oss-120b", "groq"))
    assert client.request_token_ceiling("profile.composite") == GROQ_FREE_TIER_TPM
    monkeypatch.setattr(client, "route", lambda task, prefer_strong=None: (
        "https://api.deepseek.com", "k", "deepseek-flash", "deepseek"))
    assert client.request_token_ceiling("profile.composite") is None


def test_local_route_without_a_url_is_an_llm_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = LLMClient()
    client.settings = client.settings.model_copy(update={"local_llm_base_url": ""})
    monkeypatch.setattr("dreamjob.llm.client.admin_config", lambda: {})
    with pytest.raises(LLMError, match="local"):
        client.local_route()


def test_a_profile_kept_local_is_not_tried_twice_on_the_local_model() -> None:
    # With profile in DREAMJOB_LOCAL_LLM_TASKS the "cloud" call routes back to
    # the same local model: a second wait of up to ten minutes for the same
    # failure, and the profile must not reach the cloud anyway.
    llm = _FakeLLM(local=LLMError("timed out"), cloud=AssertionError("not sent"),
                   ceiling=None, kept_local=True)
    data, _, reason = _run(llm)
    assert data is None and [c["side"] for c in llm.calls] == ["local"]
    assert "kept on the local model" in reason
