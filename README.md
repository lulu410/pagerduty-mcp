# PagerDuty MCP Server

An [MCP](https://modelcontextprotocol.io) server that lets an LLM answer questions about a
PagerDuty account's **on-call coverage** and **active incidents**, for example:

- "Who's on call for the Payments service right now?"
- "Are there any open high-urgency incidents, and has anyone acknowledged them?"
- "What do I need to know to start working on incident #6?"

Built on the official MCP Python SDK (`mcp` v2, `MCPServer`) and `httpx`, starting from the
[interview skeleton](https://github.com/PagerDuty/interview-skeleton/tree/main/python_mcp).

## Tools

| Tool | Input | Returns |
|---|---|---|
| `get_oncall_for_service` | `service`: name (case-insensitive, partial OK) or ID | Each on-call person **once**: first/last name, escalation level(s), schedule or direct, shift end, time zone, contact methods grouped as `email` / `phone` / `sms`. An empty list is flagged as a coverage gap. |
| `list_open_incidents` | optional `service`, `urgency` (`high`/`low`), `status` (`triggered`/`acknowledged`), `limit`, `offset` | Open incidents, high urgency and oldest first, each with assignees and acknowledgers, plus a `summary` of counts (such as `high_urgency_unacknowledged`) and pagination info (`has_more`, `next_offset`). |
| `get_incident_context` | `incident`: ID or number (`Q1V5…`, `6`, `#6`) | One call with everything needed to start investigating: incident summary, service description, triggering alerts with clipped details, notes, a timeline of major events, and who is on call on the escalation policy, with contact methods. A partial failure fills `warnings`; the rest of the result is still returned. |
| `list_services` | optional `query` | Service ID, name, status and escalation policy, for finding the right service. |

All tools are annotated `readOnlyHint: true`. The server also sends MCP `instructions`
describing which tool to use for which kind of question.

## Running it

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
export PAGERDUTY_API_TOKEN=y_NbAkKc66ryYTWUXYEu   # demo token from the assignment

uv run pytest                       # 31 offline tests (HTTP mocked with respx)
PD_LIVE=1 uv run pytest -k live     # optional smoke test against the real API

uv run pagerduty-mcp                # start the MCP server on stdio (an MCP client normally launches it)
```

### Connecting an LLM

**Claude Code.** The repo includes a project `.mcp.json`. Export `PAGERDUTY_API_TOKEN`, run
`claude` in this directory and approve the `pagerduty` server, then ask
"who's on call for Widget Pro Beta?". To add it from anywhere else:

```bash
claude mcp add pagerduty -e PAGERDUTY_API_TOKEN=$PAGERDUTY_API_TOKEN -- uv --directory /path/to/repo run pagerduty-mcp
```

**Claude Desktop / Cursor / other MCP clients.** Add a stdio server:

```json
{
  "mcpServers": {
    "pagerduty": {
      "command": "uv",
      "args": ["--directory", "/path/to/repo", "run", "pagerduty-mcp"],
      "env": { "PAGERDUTY_API_TOKEN": "<token>" }
    }
  }
}
```

**MCP Inspector**, to call the tools by hand:
`npx @modelcontextprotocol/inspector -e PAGERDUTY_API_TOKEN=$PAGERDUTY_API_TOKEN uv run pagerduty-mcp`

**Bundled demos**

```bash
# Scripted tool-call sequence over real MCP stdio (no LLM needed):
uv run python demo/scripted.py

# Claude agent loop over the same MCP connection (needs ANTHROPIC_API_KEY):
uv run python demo/agent.py "Are there any open high-urgency incidents, and has anyone acknowledged them?"
uv run python demo/agent.py      # interactive
```

`demo/agent.py` is a ~100-line hand-written tool-use loop. It lists the MCP tools, passes them
to Claude, runs the tool calls the model asks for (in parallel), and prints every call and
result, so you can watch how the model uses the tools.

## Layout

```
src/pagerduty_mcp/
  client.py   PagerDuty HTTP: auth, retries/backoff, rate limits, pagination, error mapping
  tools.py    tool logic: name resolution, API calls, shaping output for an LLM (no MCP code)
  server.py   MCP layer: tool registration, argument schemas, errors -> MCP tool errors
demo/         scripted.py (no LLM) and agent.py (Claude) harnesses
tests/        client, tool, and MCP-layer tests
```

The three layers are kept separate on purpose. `tools.py` can be tested without MCP, and
`client.py` is the only file that knows about HTTP status codes and headers.

## Design decisions

### Inputs and outputs designed for an LLM

- **Accept what a person would type.** `service` takes a name, a partial name or an ID, and
  `incident` takes an ID or `#6`. Names are resolved inside the tool, so the model doesn't
  have to chain a lookup call first, which saves a round trip and an opportunity to get it
  wrong. If a name matches several services, the tool returns the candidates in an error and
  asks the model to choose or ask the user. It never picks one silently: paging the wrong
  team's on-call is worse than asking.
- **Return answers, not raw API objects.** Self links, type refs, avatars and colors are
  dropped. Answers to likely questions are computed up front: `summary.high_urgency_unacknowledged`,
  `open_for: "32d 6h"` (models are unreliable at date arithmetic), a person on several
  escalation levels shows up once with `escalation_levels: [1, 3]`, and the timeline runs
  oldest first.
- **Return IDs too**, so the model can chain calls, for example from `list_open_incidents`
  to `get_incident_context`.
- **Say explicitly when something is missing.** An empty on-call list comes with a
  "coverage gap" note, an incident with no alerts says it was probably created manually, and
  partial failures go in `warnings`. The model shouldn't have to guess what an empty list means.
- **Keep responses small.** Free text is clipped (alert details to 1,500 chars, notes to
  1,000), alerts are capped at 10 (with the total count still shown), and the timeline uses
  `is_overview=true`, so major state changes appear but individual notifications don't.
- **Treat incident text as untrusted.** Alert bodies, notes and titles come from monitoring
  tools and people. `get_incident_context` includes a `content_notice` saying to treat them
  as data. See the hardening section below for the stronger controls.

### Pagination

- PagerDuty list endpoints use offset/limit/`more`. `client.paginate()` walks the pages with
  a hard `max_items` cap and reports `truncated`, so one tool call can't turn into hundreds of
  requests on a large account.
- `list_open_incidents` does **not** fetch every page. It returns one page plus
  `total_matching`, `has_more` and `next_offset`, so the model decides whether it needs more.
  Incident lists can be large, and the model usually needs only the top few.
- Inside a tool (on-call lists, service search), all pages are fetched up to the cap, because
  a partial on-call list would be a wrong answer.

### Errors

- `client.py` maps HTTP failures to `PagerDutyAPIError(message, retryable, retry_after)`,
  with messages written for the model: 401 says the token is a configuration problem and
  retrying won't help, 403 says to tell the user, 404 becomes a tool-specific hint (such as
  "list_open_incidents shows valid numbers"), and 400 passes PagerDuty's validation messages
  through.
- `server.py` turns expected failures into MCP `ToolError`s, which reach the model as
  `isError: true` results it can recover from. Retryable failures are prefixed `[retryable]`.
  Unexpected exceptions are logged on the server, and the client sees only a generic message,
  so internals aren't leaked.
- Bad arguments, such as `urgency: "medium"`, are rejected by the JSON schema before any API call.

### Rate limits and retries

- PagerDuty allows about 960 requests per minute per token and returns `ratelimit-limit`,
  `ratelimit-remaining` and `ratelimit-reset` headers.
- On **429**, the client waits as long as `Retry-After` or `ratelimit-reset` asks, plus a
  little jitter. If that wait is longer than `max_retry_wait` (20 s), it **fails fast** with
  `[retryable] … retry after N seconds` instead of leaving the agent hanging for a minute.
- On **5xx, timeouts and connection errors**, it retries with exponential backoff and jitter,
  up to 3 times. Only GETs are retried, so every retry is safe.
- A semaphore limits concurrent requests to 5, so the parallel calls in
  `get_incident_context` can't burst past the limit.

### Findings from the API worth knowing

- **`/incidents` only searches a recent time window by default.** The one open incident in the
  test account (#6, opened 2026-11-05) **does not appear** in
  `GET /incidents?statuses[]=triggered` without `date_range=all`. Old incidents that are still
  open are exactly the ones you most need to see, so `list_open_incidents` always sends
  `date_range=all` (and a test checks for it).
- `/oncalls?include[]=users` returns contact-method **references without addresses**. Adding
  `include[]=contact_methods` expands them inline, which avoids one `/users/{id}/contact_methods`
  call per person. If expansion ever stops working, the code falls back to per-user fetches
  (tested).
- `sort_by` takes a comma-separated list (`urgency:desc,created_at:asc`). Repeating the
  parameter keeps only the last value.
- `/incidents/{id}` also accepts the incident number, so `#6` needs no extra lookup.

## Assumptions and tradeoffs

- **First and last name**: PagerDuty stores a single `name`. I split it on the first space
  ("Mary Jo Van Dyke" becomes "Mary" + "Jo Van Dyke"). That's wrong for some naming
  conventions, so the `user_id` is always returned as well.
- **Who counts as "on call for a service"**: the people currently on call at **every level**
  of the service's escalation policy, sorted by level. Level 1 is who gets paged; higher
  levels are escalation backups. I return all levels because "who can I escalate to" is the
  usual next question.
- **Contact methods**: email, phone and SMS only. Push notifications are left out because a
  person can't contact someone that way. Disabled methods are kept and flagged
  `enabled: false` rather than hidden.
- **"Open" means `triggered` or `acknowledged`.** Sorted by urgency, then oldest first.
- **`get_incident_context` makes 6 API calls** (5 of them in parallel). That's more than
  the other tools, in exchange for answering in one call instead of 5 model round trips.
  The cost in latency and rate-limit budget is acceptable for one incident; for a list of
  incidents it wouldn't be, which is why the list tool stays lightweight.
- **Not built**: caching, related/past incidents (that endpoint needs paid AIOps features),
  service dependencies, change events, and write actions.

## Before pointing an agent at a real customer account

1. **Auth and tenancy.** Use one scoped, read-only token per customer, ideally a PagerDuty
   OAuth app with read scopes, never a shared global key. In a hosted (HTTP) deployment, the
   PagerDuty client comes from the authenticated MCP session (`set_client` per tenant), never
   from a global, so one customer's data can't reach another.
2. **Rate limits across many customers and agents.** PagerDuty's limit is per token or
   account, but many agent sessions can share one. A shared token bucket per account (for
   example in Redis), driven by the `ratelimit-remaining` header, would replace the
   per-process semaphore. Add short-TTL caches for services and escalation policies (they
   rarely change) and per-tenant concurrency caps.
3. **Write actions** (acknowledge, resolve, reassign, add note). Make them separate tools
   annotated `destructiveHint`. Have them return a preview first and run only after explicit
   human confirmation (MCP elicitation), using the confirming user's own identity (the
   `From:` header) so PagerDuty's audit log shows who did it. Send idempotency keys and
   **never retry non-idempotent POSTs** automatically (the current retry logic is GET-only on
   purpose). Allow destructive tools per tenant, not by default.
4. **Prompt injection.** Incident titles, alert payloads and notes can be written by anyone
   who can send an event to PagerDuty. Once write tools exist, a read must never directly
   trigger a write: require confirmation, keep untrusted content clearly delimited, and
   consider a policy layer that checks the arguments of every write.
5. **Personal data.** The tools return phone numbers and emails. Decide per tenant whether the
   model should see them, mask them by default, and log access.
6. **Observability.** Use structured logs per tool call (tenant, tool, latency, API calls
   made, 429s, errors), trace IDs from model to tool to PagerDuty, and alert on error and
   429 rates.
7. **Evals.** Build a set of real questions with expected tool calls and answers, run in CI
   against a seeded test account, so changes to tool descriptions or output don't quietly
   degrade answers.

## AI usage

I built this with Claude Code as a pair programmer.

- **Exploration:** Claude Code probed the PagerDuty API with the demo token before any code was written. That surfaced the behaviors listed under "Findings from the API": the `date_range=all` gap, inline contact-method expansion, and comma-separated `sort_by`.
- **Implementation:** the AI proposed the task-shaped tool set and the client / tools / server split, and wrote the first version of the code, tests and README.
- **My part:** I set the scope from the assignment, then went through the code file by file with the AI, checking the reasoning behind each decision (retry policy, GET-only retries and why non-idempotent writes must not be retried blindly, service-name disambiguation, pagination caps) until I could explain and defend it.
- **Verification:** the offline test suite (HTTP mocked), a live smoke test, and the scripted MCP demo, all run against the real test account.
