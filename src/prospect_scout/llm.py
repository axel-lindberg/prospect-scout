"""Thin, provider-agnostic LLM wrapper: parse(system, user, schema) -> parsed model + usage.

This is the only module that imports a provider SDK. Other modules depend on the
`LLMClient` protocol, so tests can pass a fake client and Claude/Gemini can be added later.
"""

from dataclasses import dataclass
from typing import Generic, Protocol, TypeVar

import httpx
from openai import AsyncOpenAI, OpenAIError
from pydantic import BaseModel

from prospect_scout.config import Settings

T = TypeVar("T", bound=BaseModel)


class LLMError(Exception):
    """The LLM call failed, refused, or returned nothing we could parse."""


class MissingAPIKeyError(LLMError):
    """No API key configured for the LLM provider."""


@dataclass(frozen=True)
class Usage:
    input_tokens: int  # all input tokens, including cached ones
    output_tokens: int
    cached_input_tokens: int = 0  # the part of input_tokens served from the provider's prompt cache

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cached_input_tokens + other.cached_input_tokens,
        )

    def cost_usd(
        self, input_usd_per_mtok: float, output_usd_per_mtok: float, cached_input_usd_per_mtok: float | None = None
    ) -> float:
        """Cost given per-million-token prices. Cached input is billed at its own price if given."""
        cached_price = input_usd_per_mtok if cached_input_usd_per_mtok is None else cached_input_usd_per_mtok
        uncached = self.input_tokens - self.cached_input_tokens
        return (
            uncached * input_usd_per_mtok
            + self.cached_input_tokens * cached_price
            + self.output_tokens * output_usd_per_mtok
        ) / 1_000_000


@dataclass(frozen=True)
class ParseResult(Generic[T]):
    parsed: T
    usage: Usage


class LLMClient(Protocol):
    async def parse(
        self, *, system: str, user: str, schema: type[T], model: str, temperature: float | None = None
    ) -> ParseResult[T]:
        """Call the model and return an instance of `schema` plus token usage."""
        ...


class OpenAIClient:
    """LLMClient backed by OpenAI structured outputs (Responses API, strict JSON schema)."""

    def __init__(self, api_key: str, http_client: httpx.AsyncClient | None = None) -> None:
        # max_retries: the SDK already retries 429/5xx/timeouts with backoff
        self._client = AsyncOpenAI(api_key=api_key, http_client=http_client, max_retries=2)

    async def parse(
        self, *, system: str, user: str, schema: type[T], model: str, temperature: float | None = None
    ) -> ParseResult[T]:
        extra = {} if temperature is None else {"temperature": temperature}
        try:
            resp = await self._client.responses.parse(
                model=model,
                input=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                text_format=schema,
                **extra,
            )
        except OpenAIError as e:
            raise LLMError(f"{type(e).__name__}: {e}") from e
        if resp.output_parsed is None:
            raise LLMError(f"no parsed output (status={resp.status}); the model may have refused")
        u = resp.usage
        cached = (u.input_tokens_details.cached_tokens or 0) if u and u.input_tokens_details else 0
        usage = Usage(u.input_tokens, u.output_tokens, cached) if u else Usage(0, 0)
        return ParseResult(resp.output_parsed, usage)

    async def aclose(self) -> None:
        await self._client.close()


def make_llm(settings: Settings) -> OpenAIClient:
    """Build the configured client. Raises MissingAPIKeyError instead of crashing later."""
    if not settings.openai_api_key:
        raise MissingAPIKeyError("OPENAI_API_KEY is not set; add it to .env (see .env.example)")
    return OpenAIClient(settings.openai_api_key)
