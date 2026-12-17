"""Unit tests for GeminiProvider retry and fallback behaviour (no network)."""

from types import SimpleNamespace

import httpx2
import pytest
from google.genai import errors, types
from pydantic import BaseModel

from app.ai.provider import AIServiceError, GeminiProvider


class DummyOut(BaseModel):
    answer: str


def _fake_response(model_version: str, answer: str = "ok", thoughts: int = 20):
    return SimpleNamespace(
        prompt_feedback=None,
        candidates=[SimpleNamespace(finish_reason=types.FinishReason.STOP)],
        parsed=DummyOut(answer=answer),
        text=None,
        model_version=model_version,
        usage_metadata=SimpleNamespace(
            prompt_token_count=100,
            candidates_token_count=50,
            thoughts_token_count=thoughts,
        ),
    )


def _api_error(code: int, message: str = "busy") -> errors.APIError:
    return errors.ServerError(code, {"error": {"code": code, "message": message}}, None) if code >= 500 else errors.ClientError(
        code, {"error": {"code": code, "message": message}}, None
    )


def _make_provider(handler, fallback: str = "gemini-3.5-flash-lite", attempts: int = 2) -> GeminiProvider:
    p = GeminiProvider(
        api_key="test-key",
        thinking_level="medium",
        fallback_model=fallback,
        primary_attempts=attempts,
        retry_delay_s=0.0,
    )
    p._client = SimpleNamespace(models=SimpleNamespace(generate_content=handler))
    return p


def test_retries_primary_then_falls_back_on_503():
    calls = []

    def handler(*, model, contents, config):
        calls.append(model)
        if model == "gemini-3.8-flash":
            raise _api_error(503, "high demand")
        return _fake_response(model_version=model)

    provider = _make_provider(handler)
    result = provider.generate(system="sys", user="usr", output=DummyOut, model="gemini-3.8-flash")

    assert calls == ["gemini-3.8-flash", "gemini-3.8-flash", "gemini-3.5-flash-lite"]
    assert result.model == "gemini-3.5-flash-lite"
    assert result.output.answer == "ok"
    assert result.input_tokens == 100
    assert result.output_tokens == 70  # candidates (50) + thoughts (20)


def test_succeeds_on_primary_retry_without_fallback():
    calls = []

    def handler(*, model, contents, config):
        calls.append(model)
        if len(calls) == 1:
            raise _api_error(504, "deadline")
        return _fake_response(model_version=model)

    provider = _make_provider(handler)
    result = provider.generate(system="sys", user="usr", output=DummyOut, model="gemini-4-hydrogen")

    assert calls == ["gemini-4-hydrogen", "gemini-4-hydrogen"]
    assert result.model == "gemini-4-hydrogen"


def test_raises_busy_error_when_fallback_also_fails():
    def handler(*, model, contents, config):
        raise _api_error(503, "high demand")

    provider = _make_provider(handler)
    with pytest.raises(AIServiceError, match="temporarily busy"):
        provider.generate(system="sys", user="usr", output=DummyOut, model="gemini-3.8-flash")


def test_auth_error_does_not_retry_or_fallback():
    calls = []

    def handler(*, model, contents, config):
        calls.append(model)
        raise _api_error(403, "forbidden")

    provider = _make_provider(handler)
    with pytest.raises(AIServiceError, match="GEMINI_API_KEY"):
        provider.generate(system="sys", user="usr", output=DummyOut, model="gemini-3.8-flash")
    assert calls == ["gemini-3.8-flash"]


def test_timeout_retries_primary_then_falls_back():
    calls = []

    def handler(*, model, contents, config):
        calls.append(model)
        if model == "gemini-4-hydrogen":
            raise httpx2.ReadTimeout("timed out")
        return _fake_response(model_version=model)

    provider = _make_provider(handler)
    result = provider.generate(system="sys", user="usr", output=DummyOut, model="gemini-4-hydrogen")

    assert calls == ["gemini-4-hydrogen", "gemini-4-hydrogen", "gemini-3.5-flash-lite"]
    assert result.model == "gemini-3.5-flash-lite"
