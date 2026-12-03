"""llm.py: cost maths, missing key, and the OpenAI client against a mocked HTTP transport."""

import asyncio
import json

import httpx
import pytest
from pydantic import BaseModel

from prospect_scout.llm import LLMError, MissingAPIKeyError, OpenAIClient, Usage, make_llm


class Answer(BaseModel):
    city: str | None


def _response(output: list[dict]) -> dict:
    return {
        "id": "resp_1", "object": "response", "created_at": 0, "status": "completed",
        "model": "gpt-4.1-mini", "output": output, "parallel_tool_calls": True,
        "tool_choice": "auto", "tools": [],
        "usage": {
            "input_tokens": 120, "output_tokens": 30, "total_tokens": 150,
            "input_tokens_details": {"cached_tokens": 100}, "output_tokens_details": {"reasoning_tokens": 0},
        },
    }


def _message(content: dict) -> dict:
    return {"type": "message", "id": "msg_1", "status": "completed", "role": "assistant", "content": [content]}


def _client(body: dict, seen: list[dict]) -> OpenAIClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=body)

    return OpenAIClient("sk-test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_usage_cost():
    assert Usage(1_000_000, 500_000).cost_usd(0.40, 1.60) == pytest.approx(1.20)
    assert Usage(0, 0).cost_usd(0.40, 1.60) == 0


def test_usage_cost_with_cached_input():
    # 1M input of which 600k cached: 400k * 0.40 + 600k * 0.10 = 0.16 + 0.06
    assert Usage(1_000_000, 0, 600_000).cost_usd(0.40, 1.60, 0.10) == pytest.approx(0.22)
    assert Usage(1_000_000, 0, 600_000).cost_usd(0.40, 1.60) == pytest.approx(0.40)  # no cached price given


def test_usage_add():
    assert Usage(10, 2, 1) + Usage(5, 3, 4) == Usage(15, 5, 5)


def test_make_llm_without_key_raises_clear_error(settings):
    with pytest.raises(MissingAPIKeyError, match="OPENAI_API_KEY"):
        make_llm(settings)


def test_openai_client_parses_and_reports_usage():
    seen: list[dict] = []
    body = _response([_message({"type": "output_text", "text": '{"city": "Stockholm"}', "annotations": []})])
    client = _client(body, seen)
    result = asyncio.run(client.parse(system="sys", user="usr", schema=Answer, model="gpt-4.1-mini", temperature=0))

    assert result.parsed == Answer(city="Stockholm")
    assert result.usage == Usage(120, 30, 100)
    sent = seen[0]
    assert sent["model"] == "gpt-4.1-mini"
    assert [m["role"] for m in sent["input"]] == ["system", "user"]
    assert sent["text"]["format"]["type"] == "json_schema" and sent["text"]["format"]["strict"] is True
    assert sent["temperature"] == 0


def test_openai_client_omits_temperature_when_none():
    seen: list[dict] = []
    body = _response([_message({"type": "output_text", "text": '{"city": null}', "annotations": []})])
    asyncio.run(_client(body, seen).parse(system="s", user="u", schema=Answer, model="m"))
    assert "temperature" not in seen[0]


def test_openai_client_refusal_raises():
    body = _response([_message({"type": "refusal", "refusal": "I can't help with that."})])
    with pytest.raises(LLMError, match="refused"):
        asyncio.run(_client(body, []).parse(system="s", user="u", schema=Answer, model="m"))


def test_openai_client_http_error_becomes_llm_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "bad key", "type": "invalid_request_error"}})

    client = OpenAIClient("sk-test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(LLMError, match="AuthenticationError"):
        asyncio.run(client.parse(system="s", user="u", schema=Answer, model="m"))
