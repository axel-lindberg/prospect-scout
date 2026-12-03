# Make scenario: Google Sheet row → API → HubSpot + Slack

Adding a domain to a Google Sheet starts a run. The API answers `202` at once, researches the
company in the background, upserts it in HubSpot with a note (the email draft, never sent) and
posts a summary line to Slack.

```
Google Sheets: Watch New Rows  →  HTTP: Make a request (POST /runs)  →  prospect-scout API
                                                                          ├─ HubSpot company + note
                                                                          └─ Slack message
```

![Make scenario: Google Sheets Watch New Rows → HTTP POST /runs, with a successful run log](scenario.png)

Make only starts the run. HubSpot and Slack are written by the backend, so the scenario has no
CRM or Slack modules and needs no CRM or Slack connection.

## 1. Server

In `.env` (see `.env.example`):

```bash
OPENAI_API_KEY=...
HUBSPOT_TOKEN=...            # optional: without it the run skips HubSpot
SLACK_WEBHOOK_URL=...        # optional: Slack app > Incoming Webhooks > add to a channel
WEBHOOK_SECRET=...           # required: e.g. python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Start the API and expose it (the tunnel URL changes on every start):

```bash
uvicorn prospect_scout.api:create_app --factory --port 8000
cloudflared tunnel --url http://localhost:8000     # prints https://<random>.trycloudflare.com
```

Check it: `curl https://<random>.trycloudflare.com/health` → `{"ok":true}`.

## 2. Google Sheet

One sheet with a header row and the domain in column A:

| domain |
|---|
| stripe.com |

## 3. Scenario

1. **Google Sheets → Watch New Rows.** Pick the spreadsheet and sheet, "Table contains headers:
   Yes", and "Limit" 10. When asked where to start, choose rows added from now on.
2. **HTTP → Make a request.**
   - URL: `https://<random>.trycloudflare.com/runs`
   - Method: `POST`
   - Headers: `X-Webhook-Secret` = your `WEBHOOK_SECRET`
   - Body content type: `application/json`, body as a JSON string:
     `{"domains": ["<domain>"]}`, where `<domain>` is column A mapped from module 1 (click
     between the quotes and pick "domain (A)" in the mapping panel)
   - Parse response: Yes
3. Schedule: every 15 minutes (or "Run once" for a demo).

The API normalises the cell (`https://www.Stripe.com/` → `stripe.com`). A cell that is not a
domain gets `422`, which shows as an error in the scenario's history; `401` means the secret is
wrong, `503` means the server is missing `OPENAI_API_KEY` or `WEBHOOK_SECRET`.

## 4. Check a run

```bash
curl -H "X-Webhook-Secret: $WEBHOOK_SECRET" https://<random>.trycloudflare.com/runs/<run_id>
```

Statuses: `queued` (waiting for the run before it: runs go one at a time), `running`, `done`
(per-domain errors are in `results`), `failed` (a crash; Slack is told), `interrupted` (the
server stopped mid-run).

## 5. Blueprint

`scenario.json` is the exported scenario (EU zone, `eu1.make.com`). To use it: Create a new
scenario → ⋯ → **Import Blueprint**, then pick your own Google connection and spreadsheet in
module 1, and in module 2 replace `<API_URL>` with `https://<random>.trycloudflare.com/runs` and
`<WEBHOOK_SECRET>` with yours. When exporting again, put those placeholders back before committing.
