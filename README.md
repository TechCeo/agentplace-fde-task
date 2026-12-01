# Brightside booking integration

An Agentplace agent for a fictional home-services company, **Brightside Home Services**, lets a customer pick one of 5 services and submit a request with their contact details and a preferred time. This service sits between the agent and the external system (Airtable). It validates every field, makes sure the same request is never created twice, and handles the external system being down without ever telling the customer their booking is confirmed when it is not.

- **Agent:** https://0xd29csdsdwz.run.agentplace.io/
- **External system:** Airtable table `Requests` (or an in-memory mock with the same behavior, for running locally)
- **Stack:** Python 3.11+, FastAPI, SQLite, httpx

## Run it in under 5 minutes

```bash
make install            # creates .venv and installs dependencies
make test               # 37 unit tests: success, incomplete data, duplicates, outages
cp .env.example .env    # optional; defaults use the in-memory mock
API_KEY=dev make run    # http://localhost:8000/docs
```

No Airtable account is needed for the tests or a local run: `UPSTREAM=mock` (the default) uses an in-memory store that behaves like Airtable's upsert. To use real Airtable, see [docs/airtable-setup.md](docs/airtable-setup.md).

### Try the four required cases by hand

```bash
H='-H X-API-Key:dev -H Content-Type:application/json'
BODY='{"service_id":"plumbing-repair","name":"Ada Lovelace","email":"ada@example.com",
       "phone":"+1 415 555 0100","preferred_time":"2026-12-08T10:00:00-08:00"}'

# 1. Success -> 201 created
curl -s -X POST localhost:8000/requests $H -H 'Idempotency-Key: demo-1' -d "$BODY"

# 2. Incomplete data -> 422 with one error per field
curl -s -X POST localhost:8000/requests $H -d '{"service_id":"plumbing-repair","name":"Ada"}'

# 3. Repeated submission -> 200 duplicate, same request_id, still one record
curl -s -X POST localhost:8000/requests $H -H 'Idempotency-Key: demo-1' -d "$BODY"

# 4. Unavailable service -> 503 queued, NOT confirmed; delivered once it recovers
curl -s -X POST 'localhost:8000/admin/down-mode?enabled=true' -H X-API-Key:dev
curl -s -X POST localhost:8000/requests $H -d "${BODY/plumbing-repair/hvac-tune-up}"
curl -s -X POST 'localhost:8000/admin/down-mode?enabled=false' -H X-API-Key:dev
curl -s -X POST localhost:8000/admin/flush-queue -H X-API-Key:dev
```

(Pick a `preferred_time` that is in the future, Monday to Saturday, 08:00 to 18:00 Pacific.)

### End-to-end suite against the live service

`tests/e2e/e2e.mjs` runs 73 scenarios against a running deployment and the real Airtable table. Before and after each one it counts the actual Airtable rows through `GET /admin/upstream-records`, so every "no record was created" claim is checked downstream, not inferred from the response.

```bash
API_KEY=... node tests/e2e/e2e.mjs https://brightside-booking-integration.onrender.com
```

Each run uses its own email addresses, so runs never collide with each other or with real data. It covers success, incomplete data, the same request twice, a new key, no key and different casing, a reused key, 20 concurrent duplicates, an outage followed by recovery, and 19 malformed or hostile inputs.

## How it fits together

```mermaid
flowchart LR
    C([Customer]) -->|chat / voice| A[Agentplace agent<br/>GPT-6 Luna]
    A -->|"POST /requests<br/>X-API-Key, Idempotency-Key"| S

    subgraph S[Integration service - this repo]
        V[1. Validate fields<br/>service, email, phone, time] --> L[(2. SQLite ledger<br/>UNIQUE fingerprint<br/>UNIQUE idempotency key)]
        L --> D[3. Deliver<br/>timeout 5s, 3 attempts<br/>exponential backoff + jitter]
        Q[Queue retry loop<br/>every 60s] --> D
    end

    D -->|"upsert on Request ID"| AT[(Airtable<br/>Requests table)]
    D -. "503 / timeout / 429" .-> Q
    S -->|"status + message_for_customer"| A
```

**What goes where**

| In the agent (Agentplace) | In code (this service) | Before go-live |
| --- | --- | --- |
| Conversation, helping the customer choose a service, asking for missing details, reading back a summary and getting a yes, relaying the returned message word for word | Field validation, dedupe, retries, timeouts, the status of every request, structured logs, secrets | Shared API key on the endpoint, Airtable token scoped to one base, monitoring of `queued` and `failed` requests, this runbook |

The agent is good at conversation and bad at guarantees. Anything that must always hold (no duplicates, no invalid records, no false confirmations) is enforced in code, not in the prompt.

### Duplicate protection, three layers

1. **Idempotency-Key header.** The same key always returns the same request. Reusing a key for a *different* request is rejected with `409`.
2. **Content fingerprint.** `service + email + preferred time` (after normalizing) identifies the request even when the agent sends no key or a new one, for example when a customer says "submit it again".
3. **Upsert in Airtable on a deterministic `Request ID`.** If a write lands but the response is lost (timeout), the retry updates the same row instead of creating a second one. Because the ID is derived from the request content, this holds even if the local ledger were lost.

Both database constraints are `UNIQUE`, so ten concurrent identical submissions still create one record (see `test_concurrent_double_submit_creates_one_record`).

### When the external system is unavailable

```mermaid
sequenceDiagram
    participant A as Agent
    participant S as Integration service
    participant AT as Airtable
    A->>S: POST /requests
    S->>AT: upsert (attempt 1)
    AT--xS: 503
    S->>AT: upsert (attempt 2, after ~0.5s)
    AT--xS: timeout
    S->>AT: upsert (attempt 3, after ~1s)
    AT--xS: 503
    S-->>A: 503 queued, Retry-After: 60<br/>"saved but NOT yet confirmed, ref BRS-..."
    Note over S: retry loop every 60s
    S->>AT: upsert (same Request ID)
    AT-->>S: 200
    Note over S: status = created
```

Only transient errors are retried (timeouts, connection errors, `429`, `5xx`). A `4xx` from Airtable means the request itself is wrong, so it is marked `failed` and not retried.

## API

| Status | HTTP | Meaning | What the agent tells the customer |
| --- | --- | --- | --- |
| `created` | 201 | Written to Airtable | Saved, here is your reference, the team will confirm the time |
| `duplicate` | 200 | Already have this exact request | You already submitted this, here is the original reference |
| `pending` | 202 | An identical request is being saved right now | Saving now, here is your reference |
| `invalid` | 422 | Field-level `errors` list | Ask only for the fields listed |
| `conflict` | 409 | Idempotency-Key reused for a different request | (agent bug; start a new key) |
| `queued` | 503 | Airtable unavailable after retries; stored, will retry | Saved but **not yet confirmed**; we will email you |

Every response includes `message_for_customer`, so the agent never has to invent the wording of a confirmation.

Other endpoints: `GET /services`, `GET /requests/{id}`, `GET /health`, `POST /admin/down-mode?enabled=true|false`, `POST /admin/flush-queue`. Interactive docs at `/docs`.

## Operating it (runbook)

- **Deploy:** `render.yaml` deploys to Render. Set `AIRTABLE_TOKEN` and `AIRTABLE_BASE_ID`; `API_KEY` is generated, then paste it into the agent's connection settings.
- **Logs:** one JSON line per event with `request_id`, `attempt` and `error`. Search by the reference the customer quotes.
- **Airtable is down:** nothing to do. Requests queue and are retried every `QUEUE_RETRY_INTERVAL_S`. Check `GET /requests/{id}` for any customer who asks.
- **A request is `failed`:** Airtable rejected it (often a renamed field or an expired token). Fix the cause; the customer's next submission of the same request retries it automatically.
- **Rotate the API key:** change `API_KEY` on the service and in the agent at the same time.

## Known limits

- SQLite on a single instance. For several instances, swap the ledger for Postgres; the `UNIQUE` constraints carry over unchanged.
- Render's free disk is ephemeral, so the ledger can reset on redeploy. A request that is new to the ledger is first looked up in Airtable by its deterministic `Request ID`, so a resubmission after a restart still gets an honest `duplicate`, and the upsert prevents a second row even if that lookup fails.
- No double-booking check across customers: this models a request for a preferred time that the team confirms, not a live calendar.
