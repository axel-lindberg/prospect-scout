"""Fake clients for offline tests."""

import json
from dataclasses import dataclass, field

import httpx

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


class FakeHubSpot:
    """In-memory HubSpot CRM v3 behind httpx.MockTransport: companies, search, notes, properties.

    `search_lag=True` models HubSpot's search index lag: companies created through the API never
    show up in search (only `indexed` ones do), so dedup must not rely on search alone.
    `fail` maps "METHOD path" (a path ending in / is a prefix) to a list of status codes to return before succeeding."""

    def __init__(self, search_lag: bool = False) -> None:
        self.companies: dict[str, dict] = {}  # id -> properties
        self.created_at: dict[str, str] = {}
        self.indexed: set[str] = set()
        self.notes: dict[str, dict] = {}  # id -> {"properties", "associations"}
        self.groups: dict[str, dict] = {}
        self.properties: dict[str, dict] = {}
        self.requests: list[tuple[str, str]] = []
        self.fail: dict[str, list[int]] = {}
        self.search_lag = search_lag
        self.stale: dict[str, dict] = {}  # deleted companies still in the search index: id -> properties
        self._next = 1000

    def add_company(self, props: dict, created_at: str = "2025-01-01T00:00:00Z") -> str:
        """A company that already exists (made by a person) and is in the search index."""
        cid = self._id()
        self.companies[cid], self.created_at[cid] = dict(props), created_at
        self.indexed.add(cid)
        return cid

    def notes_for(self, cid: str) -> list[dict]:
        return [n for n in self.notes.values() if any(a["to"]["id"] == cid for a in n["associations"])]

    def _id(self) -> str:
        self._next += 1
        return str(self._next)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.requests.append((method, path))
        assert request.headers["Authorization"].startswith("Bearer ")
        for key, codes in self.fail.items():
            m, prefix = key.split(" ", 1)
            hit = path.startswith(prefix) if prefix.endswith("/") else path == prefix
            if m == method and hit and codes:
                code = codes.pop(0)
                return httpx.Response(code, json={"message": "fake failure", "correlationId": "corr-1"})
        body = json.loads(request.content) if request.content else None
        if method == "GET" and path == "/account-info/v3/details":
            return httpx.Response(200, json={"portalId": 4242, "uiDomain": "app-eu1.hubspot.com"})
        cp = "/crm/v3/objects/companies"
        pp = "/crm/v3/properties/companies"
        if method == "POST" and path == f"{cp}/search":
            results = []
            for group in body["filterGroups"]:
                assert body["sorts"] == [{"propertyName": "createdate", "direction": "ASCENDING"}]
                (f,) = group["filters"]
                assert f["operator"] == "EQ"
                indexed = {cid: p for cid, p in self.companies.items() if cid in self.indexed} | self.stale
                for cid, props in indexed.items():
                    if props.get(f["propertyName"]) == f["value"]:
                        results.append({"id": cid, "properties": props, "createdAt": self.created_at.get(cid, "")})
            return httpx.Response(200, json={"total": len(results), "results": results})
        if method == "POST" and path == cp:
            cid = self._id()
            self.companies[cid], self.created_at[cid] = dict(body["properties"]), "2026-12-03T00:00:00Z"
            if not self.search_lag:
                self.indexed.add(cid)
            return httpx.Response(201, json={"id": cid, "properties": body["properties"]})
        if path.startswith(f"{cp}/"):
            cid = path.rsplit("/", 1)[1]
            if cid not in self.companies:
                return httpx.Response(404, json={"message": "not found"})
            if method == "PATCH":
                self.companies[cid].update(body["properties"])
            return httpx.Response(200, json={"id": cid, "properties": self.companies[cid]})
        if method == "POST" and path == "/crm/v3/objects/notes":
            nid = self._id()
            for a in body["associations"]:
                assert a["to"]["id"] in self.companies, "note associated with a missing company"
            self.notes[nid] = body
            return httpx.Response(201, json={"id": nid})
        if path == f"{pp}/groups" and method == "POST":
            self.groups[body["name"]] = body
            return httpx.Response(201, json=body)
        if path.startswith(f"{pp}/groups/"):
            name = path.rsplit("/", 1)[1]
            return httpx.Response(200, json=self.groups[name]) if name in self.groups else httpx.Response(404, json={})
        if path == pp and method == "POST":
            self.properties[body["name"]] = dict(body)
            return httpx.Response(201, json=body)
        if path.startswith(f"{pp}/"):
            name = path.rsplit("/", 1)[1]
            if name not in self.properties:
                return httpx.Response(404, json={"message": "property not found"})
            if method == "PATCH":
                self.properties[name].update(body)
            return httpx.Response(200, json=self.properties[name])
        raise AssertionError(f"unexpected request {method} {path}")
