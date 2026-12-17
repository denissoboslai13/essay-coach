"""The only module that talks to an AI vendor.

The rest of the app depends on the small `AIProvider` interface, so the vendor
can be swapped (or faked in tests) without touching routes or services.
"""

import logging
import time
from dataclasses import dataclass
from typing import Generic, Protocol, TypeVar

import httpx2
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ValidationError

from app.config import get_settings

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

_REFUSAL_FINISH_REASONS = {
    types.FinishReason.SAFETY,
    types.FinishReason.PROHIBITED_CONTENT,
    types.FinishReason.BLOCKLIST,
    types.FinishReason.SPII,
}
_TRANSIENT_CODES = (503, 504)


class AIServiceError(Exception):
    """The AI call failed or returned something unusable."""


@dataclass
class Completion(Generic[T]):
    """Parsed output plus what the call cost in tokens (for the usage log)."""

    output: T
    # The model that actually answered (can differ from the requested one after a fallback)
    model: str
    input_tokens: int
    output_tokens: int


class AIProvider(Protocol):
    def generate(self, *, system: str, user: str, output: type[T], model: str) -> Completion[T]:
        """Send one prompt and return the response parsed into `output`."""
        ...


class GeminiProvider:
    def __init__(
        self,
        api_key: str,
        thinking_level: str = "",
        fallback_model: str = "",
        primary_attempts: int = 2,
        retry_delay_s: float = 1.0,
    ) -> None:
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=15_000,
                # Disable hidden SDK retries so our own primary_attempts + fallback_model stay predictable and fast
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        self._thinking_level = thinking_level.strip().upper()
        self._fallback_model = fallback_model.strip()
        self._primary_attempts = max(1, primary_attempts)
        self._retry_delay_s = retry_delay_s

    def _try_model(
        self, *, model: str, user: str, config: types.GenerateContentConfig, attempts: int
    ) -> types.GenerateContentResponse:
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self._client.models.generate_content(model=model, contents=user, config=config)
            except errors.APIError as e:
                if e.code not in _TRANSIENT_CODES:
                    raise
                last_error = e
                reason = str(e.code)
            except httpx2.TimeoutException as e:
                last_error = e
                reason = "timeout"

            if attempt < attempts:
                logger.warning("Model %s busy (%s), retrying (%d/%d)", model, reason, attempt, attempts)
                if self._retry_delay_s > 0:
                    time.sleep(self._retry_delay_s)

        assert last_error is not None
        raise last_error

    def _call_with_fallback(
        self, *, model: str, user: str, config: types.GenerateContentConfig
    ) -> tuple[types.GenerateContentResponse, str]:
        """Try `model` up to `primary_attempts` times; on persistent 503/504 or timeout, fall back if configured."""
        try:
            return self._try_model(model=model, user=user, config=config, attempts=self._primary_attempts), model
        except (errors.APIError, httpx2.TimeoutException) as primary_err:
            if isinstance(primary_err, errors.APIError) and primary_err.code not in _TRANSIENT_CODES:
                raise
            if not self._fallback_model or self._fallback_model == model:
                raise
            reason = str(primary_err.code) if isinstance(primary_err, errors.APIError) else "timeout"
            logger.warning(
                "Model %s unavailable (%s) after %d attempts, falling back to %s",
                model,
                reason,
                self._primary_attempts,
                self._fallback_model,
            )
            return self._try_model(model=self._fallback_model, user=user, config=config, attempts=2), self._fallback_model

    def generate(self, *, system: str, user: str, output: type[T], model: str) -> Completion[T]:
        config = types.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=16000,
            response_mime_type="application/json",
            response_schema=output,
            thinking_config=(
                types.ThinkingConfig(thinking_level=self._thinking_level) if self._thinking_level else None
            ),
        )
        try:
            response, active_model = self._call_with_fallback(model=model, user=user, config=config)
        except errors.APIError as e:
            if e.code in (401, 403):
                raise AIServiceError("Invalid or missing GEMINI_API_KEY") from e
            if e.code == 429:
                logger.warning("Gemini API rate limit (429): %s", e.message)
                raise AIServiceError("AI rate limit reached, try again shortly") from e
            if e.code in _TRANSIENT_CODES:
                logger.warning("Gemini API temporarily unavailable (%s): %s", e.code, e.message)
                raise AIServiceError("The AI service is temporarily busy, try again in a moment") from e
            logger.error("Gemini API error %s: %s", e.code, e.message)
            raise AIServiceError(f"AI service error ({e.code})") from e
        except (httpx2.HTTPError, OSError) as e:
            logger.warning("Gemini API network/timeout error: %s: %s", type(e).__name__, e)
            raise AIServiceError("Could not reach the AI service") from e

        if response.prompt_feedback and response.prompt_feedback.block_reason:
            raise AIServiceError("The AI declined to review this text")

        candidates = response.candidates or []
        finish_reason = candidates[0].finish_reason if candidates else None
        if finish_reason in _REFUSAL_FINISH_REASONS:
            raise AIServiceError("The AI declined to review this text")

        parsed = response.parsed
        if parsed is None and response.text:
            try:
                parsed = output.model_validate_json(response.text)
            except ValidationError:
                parsed = None

        if finish_reason == types.FinishReason.MAX_TOKENS or not isinstance(parsed, output):
            logger.error("Unusable AI response, finish_reason=%s", finish_reason)
            raise AIServiceError("The AI returned an incomplete response")

        usage = response.usage_metadata
        input_tokens = (usage.prompt_token_count or 0) if usage else 0
        # Thinking tokens are billed at the output token rate
        output_tokens = ((usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)) if usage else 0
        return Completion(
            output=parsed,
            model=response.model_version or active_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )


_provider: AIProvider | None = None


def get_provider() -> AIProvider:
    """FastAPI dependency. Tests override it with a fake provider."""
    global _provider
    if _provider is None:
        settings = get_settings()
        if not settings.gemini_api_key:
            raise AIServiceError("GEMINI_API_KEY is not set (see backend/.env)")
        _provider = GeminiProvider(
            api_key=settings.gemini_api_key,
            thinking_level=settings.gemini_thinking_level,
            fallback_model=settings.gemini_fallback_model,
        )
    return _provider
