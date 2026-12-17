# Hooksmith

**Break it. Understand it.** A local webhook incident lab built with FastAPI, React, and TypeScript.

Create an inbox, capture a request, inspect its payload and headers, then replay it against a demo receiver. Simulate a failed delivery and compare the recorded attempts.

You can also enable HTTP destinations and send the same captured event to a separate service, with timeouts, connection errors, and response previews recorded in its history.

## Run locally

Prerequisites: Python 3.11+, [uv](https://docs.astral.sh/uv/), and Node.js 22.12+.

Terminal 1:

```sh
cd backend
uv sync --frozen
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Terminal 2:

```sh
cd frontend
npm ci
npm run dev
```

Open http://localhost:5173. Create an inbox using the sidebar, then click **Send sample event**. Select the captured event and try **Replay → 200** and **Simulate → 500**. Interactive API documentation lives at http://127.0.0.1:8000/docs.

## Practice real HTTP delivery

Start a separate receiver in a third terminal:

```sh
cd backend
uv run uvicorn app.receiver:app --host 127.0.0.1 --port 9001
```

Stop the main backend with Ctrl+C and restart it with named destinations:

```sh
export HOOKSMITH_DESTINATIONS='{"Practice receiver":"http://127.0.0.1:9001/receive","Unavailable receiver":"http://127.0.0.1:9001/fail","Slow receiver":"http://127.0.0.1:9001/slow"}'
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Refresh the interface, select a captured event, and choose a destination:

- **Practice receiver:** Returns 200, the body size, a SHA-256 hash of the bytes, and the event ID.
- **Unavailable receiver:** Returns 503. The attempt records an HTTP rejection.
- **Slow receiver:** Waits seven seconds. Hooksmith stops waiting after five seconds and records a timeout.
- Stop the receiver and send again to observe a connection failure.

Each click makes one delivery. HTTP deliveries run during the replay API request; no worker or retry queue is involved yet. All replays of the same event carry the same `X-Hooksmith-Event-Id`, which a future receiver can use for deduplication. The practice receiver does not deduplicate.

A timeout is ambiguous: a receiver may have processed the request even when Hooksmith did not receive its response. Do not assume that retrying is side-effect free.

Destinations are an operator-controlled mapping of names to exact URLs. The browser can select a configured name but cannot submit an arbitrary URL. Only configure receivers you control or have permission to call; local addresses are deliberately allowed for this local lab. This is not a public multi-user destination-validation system. Redirects are not followed, environment proxies are disabled, and original credentials/signatures are not forwarded. Avoid secrets in destination URLs, which are visible in the interface.

To send your own webhook, replace `INBOX_ID` with the ID from your inbox endpoint:

```sh
curl -X POST http://127.0.0.1:8000/hooks/INBOX_ID \
  -H 'Content-Type: application/json' \
  -d '{"type":"order.created","data":{"order_id":"ORD-42"}}'
```

## How it works

```text
React interface → Vite development proxy → FastAPI → SQLite
Webhook sender → POST /hooks/{inbox_id} → stored event
Replay button → FastAPI → in-process demo receiver → stored attempt
Replay button → FastAPI → HTTP destination on another server → stored attempt
```

- **React + TypeScript:** Inbox navigation, event inspection, and delivery history. Events refresh every 2.5 seconds.
- **FastAPI + Pydantic:** HTTP routes, request validation, and automatically generated API documentation.
- **SQLite:** Persistent inboxes, raw event bodies, and replay attempts in `backend/hooksmith.db`. Override its location with `HOOKSMITH_DB`.
- **HTTPX:** Sends original bytes to either the in-process demo receiver or an explicitly configured HTTP destination. Network delivery has a five-second overall deadline; response previews are limited to 16 KiB.
- **Vite:** Runs the frontend and proxies API/webhook requests to the backend, avoiding development CORS configuration.

Each replay creates a separate attempt; it does not overwrite the captured event. A replay request returns HTTP 201 when its attempt record is created, even when the receiver returns 500. Inspect the attempt's `status_code` to see the delivery outcome.

Attempts include a destination name and an optional `error`. `status_code` is null when no response headers arrived. If reading a response fails after headers arrive, the status can be present together with an error; that is still a delivery error. Any complete 2xx response counts as delivered. Other statuses, including redirects, are shown as rejected. Existing databases are upgraded automatically while preserving their captured events and attempt history.

## Current scope

This is a single-user, local development application. Bind all servers to loopback. It has no authentication, background workers, automatic retries, or production deployment configuration yet.

Capture accepts POST requests up to 256 KiB. The interface shows the latest 100 events and attempts. Binary bodies are preserved exactly and exposed as base64 in the API; the UI uses a best-effort UTF-8 preview.

Authorization, cookie, proxy-authorization, and x-api-key headers are redacted before storage. Other headers and bodies can still contain sensitive information: use synthetic events. Replays forward only the original content-type and add an event ID, not credentials or webhook signatures. Incoming query parameters are not stored.

SQLite is a deliberate first milestone choice: no database server is required. PostgreSQL and migrations become useful when adding concurrent workers and multiple users.

## Verify

```sh
cd backend
uv run pytest -q
```

```sh
cd frontend
npm run build
```

GitHub Actions runs both checks on pushes and pull requests.

## Learning roadmap

1. **Reliable delivery:** Move configured HTTP deliveries into persisted jobs, and add destination validation suitable for public multi-user use.
2. **Failure recovery:** Worker queue, exponential backoff, retry budgets, and dead-letter handling.
3. **Scenario builder:** Duplicate events, delayed delivery, and out-of-order delivery.
4. **Production foundations:** PostgreSQL migrations, authentication, workspace isolation, quotas, and retention.
5. **Observability:** Request tracing, delivery metrics, and shareable incident timelines.

Start by tracing `capture()` and `replay()` in `backend/app/main.py`, then follow the `sendSample()` and `replay()` functions in `frontend/src/main.tsx`.
