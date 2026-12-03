"""API (M7): POST /runs -> background run -> HubSpot + Slack, all offline with fakes."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from fakes import FakeHubSpot, FakeLLM
from prospect_scout import pipeline
from prospect_scout.api import MAX_DOMAINS, create_app
from prospect_scout.fetch import FetchResult, Page
from prospect_scout.hubspot import HubSpotClient, MissingTokenError
from prospect_scout.llm import MissingAPIKeyError
from prospect_scout.runs import RunStore
from prospect_scout.schemas import DraftResponse

from conftest import fixture
from test_run_cli import HOME, b2b_software

SECRET = {"X-Webhook-Secret": "s3cret"}
WEBHOOK = "https://hooks.slack.example/services/T/B/x"
GOOD = DraftResponse(
    reason_line="B2B analytics software.", subject="A question about pricing",
    body="Hi,\n\nAcme sells analytics software to businesses. Open to a chat about pricing?",
    fact_used="Analytics software",
)


async def no_sleep(s):
    pass


class Slack:
    """Records webhook posts; `codes` are returned first (then 200)."""

    def __init__(self, codes: list[int] | None = None) -> None:
        self.posts: list[str] = []
        self.codes = codes or []

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == WEBHOOK
        self.posts.append(json.loads(request.content)["text"])
        return httpx.Response(self.codes.pop(0) if self.codes else 200, text="ok")


@pytest.fixture(autouse=True)
def fake_fetch(monkeypatch):
    async def fetch(domains, settings):
        return [FetchResult(d, "ok", [Page(HOME, fixture("acme_home.txt"), from_cache=True)]) for d in domains]

    monkeypatch.setattr(pipeline, "fetch_domains", fetch)


@pytest.fixture
def api_settings(settings):
    return settings.model_copy(update={"webhook_secret": "s3cret", "slack_webhook_url": WEBHOOK})


def make_client(settings, llm=None, hubspot: FakeHubSpot | None = None, slack: Slack | None = None) -> TestClient:
    def llm_factory(s):
        if llm is None:
            raise MissingAPIKeyError("OPENAI_API_KEY is not set")
        return llm

    def hubspot_factory(s):
        if hubspot is None:
            raise MissingTokenError("HUBSPOT_TOKEN is not set")
        return HubSpotClient("t", hubspot.client(), sleep=no_sleep)

    slack_http = httpx.AsyncClient(transport=httpx.MockTransport((slack or Slack()).handle))
    app = create_app(settings, llm_factory=llm_factory, hubspot_factory=hubspot_factory, slack_http=slack_http)
    return TestClient(app)


def post_run(client: TestClient, domains=("acme.example",), headers=SECRET) -> httpx.Response:
    return client.post("/runs", json={"domains": list(domains)}, headers=headers)


# ------------------------------------------------------------------------- the M7 flow


def test_run_goes_to_hubspot_and_slack(api_settings):
    hub, slack = FakeHubSpot(), Slack()
    with make_client(api_settings, FakeLLM([b2b_software(), GOOD]), hub, slack) as client:
        resp = post_run(client, ["https://www.Acme.example/"])
        assert resp.status_code == 202
        run_id = resp.json()["run_id"]
        assert resp.json()["domains"] == ["acme.example"]
        run = client.get(f"/runs/{run_id}", headers=SECRET).json()
    assert run["status"] == "done"
    assert run["slack"] == "sent"
    (result,) = run["results"]
    (cid,) = hub.companies
    assert result["hubspot_company_id"] == cid
    assert result["hubspot_url"] == f"https://app-eu1.hubspot.com/contacts/4242/record/0-2/{cid}"
    assert len(hub.notes_for(cid)) == 1
    (text,) = slack.posts
    assert f"run `{run_id}`: 1/1 researched" in text
    assert "*acme.example* · tier A · " in text
    assert "B2B analytics software." in text
    assert f"<https://app-eu1.hubspot.com/contacts/4242/record/0-2/{cid}|HubSpot>" in text


def test_two_runs_for_one_domain_leave_one_company(api_settings):
    hub = FakeHubSpot(search_lag=True)
    llm = FakeLLM([b2b_software(), GOOD, b2b_software(), GOOD])
    with make_client(api_settings, llm, hub) as client:
        assert post_run(client).status_code == 202
        assert post_run(client).status_code == 202
    (cid,) = hub.companies
    assert len(hub.notes_for(cid)) == 2


def test_without_hubspot_token_the_run_still_reports(api_settings):
    slack = Slack()
    with make_client(api_settings, FakeLLM([b2b_software(), GOOD]), None, slack) as client:
        run = client.get(f"/runs/{post_run(client).json()['run_id']}", headers=SECRET).json()
    assert run["status"] == "done"
    (result,) = run["results"]
    assert result["hubspot_error"] == "skipped: HUBSPOT_TOKEN is not set"
    assert result["hubspot_url"] is None
    assert "tier A" in slack.posts[0] and "HubSpot" not in slack.posts[0]


def test_without_slack_webhook_slack_is_skipped(api_settings):
    settings = api_settings.model_copy(update={"slack_webhook_url": None})
    slack = Slack()
    with make_client(settings, FakeLLM([b2b_software(), GOOD]), FakeHubSpot(), slack) as client:
        run = client.get(f"/runs/{post_run(client).json()['run_id']}", headers=SECRET).json()
    assert run["status"] == "done"
    assert run["slack"] == "skipped: SLACK_WEBHOOK_URL is not set"
    assert slack.posts == []


def test_slack_failure_does_not_fail_the_run(api_settings, monkeypatch):
    monkeypatch.setattr("prospect_scout.slack.asyncio.sleep", no_sleep)
    slack = Slack([500, 500])
    with make_client(api_settings, FakeLLM([b2b_software(), GOOD]), FakeHubSpot(), slack) as client:
        run = client.get(f"/runs/{post_run(client).json()['run_id']}", headers=SECRET).json()
    assert run["status"] == "done"
    assert run["slack"].startswith("failed: HTTP 500")
    assert len(slack.posts) == 2  # one retry


def test_a_crash_marks_the_run_failed_and_tells_slack(api_settings, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("prospect_scout.api.research", broken)
    slack = Slack()
    with make_client(api_settings, FakeLLM([]), FakeHubSpot(), slack) as client:
        run = client.get(f"/runs/{post_run(client).json()['run_id']}", headers=SECRET).json()
    assert run["status"] == "failed"
    assert run["error"] == "RuntimeError: boom"
    assert "failed (acme.example): RuntimeError: boom" in slack.posts[0]


def test_a_failed_domain_is_a_slack_line_not_a_failed_run(api_settings, monkeypatch):
    async def fetch(domains, settings):
        return [FetchResult(d, "blocked", error="robots.txt disallows /") for d in domains]

    monkeypatch.setattr(pipeline, "fetch_domains", fetch)
    slack = Slack()
    with make_client(api_settings, FakeLLM([]), FakeHubSpot(), slack) as client:
        run = client.get(f"/runs/{post_run(client).json()['run_id']}", headers=SECRET).json()
    assert run["status"] == "done"
    assert run["results"][0]["ok"] is False
    assert "*acme.example* · failed: fetch blocked: robots.txt disallows /" in slack.posts[0]


# ------------------------------------------------------------------------- refusals


@pytest.mark.parametrize("headers", [{}, {"X-Webhook-Secret": "wrong"}])
def test_wrong_or_missing_secret_is_401(api_settings, headers):
    llm = FakeLLM([])
    with make_client(api_settings, llm) as client:
        assert post_run(client, headers=headers).status_code == 401
        assert client.get("/runs/x", headers=headers).status_code == 401
    assert llm.calls == []


def test_no_webhook_secret_configured_refuses_runs(settings):
    with make_client(settings, FakeLLM([])) as client:
        resp = post_run(client, headers={"X-Webhook-Secret": ""})
    assert resp.status_code == 503
    assert "WEBHOOK_SECRET is not set" in resp.json()["detail"]


def test_no_openai_key_is_503_and_no_run(api_settings):
    with make_client(api_settings, llm=None) as client:
        resp = post_run(client)
    assert resp.status_code == 503
    assert "OPENAI_API_KEY" in resp.json()["detail"]
    assert RunStore(api_settings.db_path).get("anything") is None


@pytest.mark.parametrize("domains", [[], [""], ["not a domain"], ["localhost"], ["a.com"] * (MAX_DOMAINS + 1)])
def test_bad_domains_are_422(api_settings, domains):
    with make_client(api_settings, FakeLLM([])) as client:
        assert post_run(client, domains).status_code == 422


def test_duplicate_domains_are_merged(api_settings):
    llm = FakeLLM([b2b_software(), GOOD])
    with make_client(api_settings, llm, FakeHubSpot()) as client:
        resp = post_run(client, ["acme.example", "www.acme.example", "ACME.example"])
    assert resp.json()["domains"] == ["acme.example"]


def test_unknown_run_is_404(api_settings):
    with make_client(api_settings, FakeLLM([])) as client:
        assert client.get("/runs/nope", headers=SECRET).status_code == 404


def test_health_needs_no_secret(settings):
    with make_client(settings) as client:
        assert client.get("/health").json() == {"ok": True}


def test_unfinished_runs_are_marked_interrupted_at_start(api_settings):
    store = RunStore(api_settings.db_path)
    store.create("old", ["acme.example"])
    store.start("old")
    with make_client(api_settings, FakeLLM([])) as client:
        run = client.get("/runs/old", headers=SECRET).json()
    assert run["status"] == "interrupted"


def test_slack_lines_escape_page_text(api_settings):
    bad = GOOD.model_copy(update={"reason_line": "B2B software <!channel> & <https://evil.example|click>."})
    slack = Slack()
    with make_client(api_settings, FakeLLM([b2b_software(), bad]), FakeHubSpot(), slack) as client:
        post_run(client)
    (text,) = slack.posts
    assert "<!channel>" not in text and "<https://evil" not in text
    assert "&lt;!channel&gt; &amp; &lt;https://evil.example|click&gt;" in text
