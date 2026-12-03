"""Fake clients for offline tests."""

from dataclasses import dataclass, field

from pydantic import BaseModel

from prospect_scout.llm import ParseResult, Usage


@dataclass
class FakeLLM:
    """Returns canned responses in order and records every call. An Exception in
    `responses` is raised instead of returned."""

    responses: list[BaseModel | Exception]
    usage: Usage = Usage(1000, 200)
    calls: list[dict] = field(default_factory=list)

    async def parse(self, *, system, user, schema, model, temperature=None):
        self.calls.append({"system": system, "user": user, "schema": schema, "model": model, "temperature": temperature})
        parsed = self.responses[len(self.calls) - 1]
        if isinstance(parsed, Exception):
            raise parsed
        assert isinstance(parsed, schema), f"fake response {type(parsed).__name__} is not a {schema.__name__}"
        return ParseResult(parsed, self.usage)

    async def aclose(self) -> None:
        pass
