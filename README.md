# Hooksmith

**Break it. Understand it.** A local webhook incident lab built with FastAPI, React, and TypeScript.

Create an inbox, capture a request, inspect its payload and headers, then replay it against a demo receiver. Simulate a failed delivery and compare the recorded attempts.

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
```

- **React + TypeScript:** Inbox navigation, event inspection, and delivery history. Events refresh every 2.5 seconds.
- **FastAPI + Pydantic:** HTTP routes, request validation, and automatically generated API documentation.
- **SQLite:** Persistent inboxes, raw event bodies, and replay attempts in `backend/hooksmith.db`. Override its location with `HOOKSMITH_DB`.
- **HTTPX:** Sends the original bytes to a demo ASGI receiver in the same process. This exercises HTTP request/response semantics without network delivery.
- **Vite:** Runs the frontend and proxies API/webhook requests to the backend, avoiding development CORS configuration.

Each replay creates a separate attempt; it does not overwrite the captured event. A replay request returns HTTP 201 when its attempt record is created, even when the receiver returns 500. Inspect the attempt's `status_code` to see the delivery outcome.

## Current scope

This is a single-user, local development application. Bind both servers to loopback. It has no authentication, background workers, automatic retries, external destinations, or production deployment configuration yet.

Capture accepts POST requests up to 256 KiB. The interface shows the latest 100 events and attempts. Binary bodies are preserved exactly and exposed as base64 in the API; the UI uses a best-effort UTF-8 preview.

Authorization, cookie, proxy-authorization, and x-api-key headers are redacted before storage. Other headers and bodies can still contain sensitive information: use synthetic events. Replays forward only content-type, not credentials or webhook signatures. Query parameters are not stored. The demo receiver is intentionally fixed; users cannot supply arbitrary destination URLs.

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

1. **Reliable delivery:** External destination configuration with SSRF protection, timeouts, and persisted delivery jobs.
2. **Failure recovery:** Worker queue, exponential backoff, retry budgets, and dead-letter handling.
3. **Scenario builder:** Duplicate events, delayed delivery, and out-of-order delivery.
4. **Production foundations:** PostgreSQL migrations, authentication, workspace isolation, quotas, and retention.
5. **Observability:** Request tracing, delivery metrics, and shareable incident timelines.

Start by tracing `capture()` and `replay()` in `backend/app/main.py`, then follow the `sendSample()` and `replay()` functions in `frontend/src/main.tsx`.
