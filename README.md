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

Terminal 3, the delivery worker:

```sh
cd backend
uv run python -m app.worker
```

Open http://localhost:5173. Create an inbox using the sidebar, then click **Send sample event**. Select the captured event and try **Queue delivery** or **Queue failure → 500** with the built-in demo selected. Watch the delivery jobs and attempt history update automatically. Interactive API documentation lives at http://127.0.0.1:8000/docs.

The API and worker must use the same SQLite file. Running both commands from `backend` does this by default. If using `HOOKSMITH_DB`, set the same absolute file path in both terminals. The worker does not need `HOOKSMITH_DESTINATIONS`: the API saves the authorized URL into each job when it is queued.

## Practice real HTTP delivery

Start a separate receiver in a fourth terminal:

```sh
cd backend
uv run uvicorn app.receiver:app --host 127.0.0.1 --port 9001
```

Stop the main backend with Ctrl+C and restart it with named destinations:

```sh
export HOOKSMITH_DESTINATIONS='{"Practice receiver":"http://127.0.0.1:9001/receive","Unavailable receiver":"http://127.0.0.1:9001/fail","Slow receiver":"http://127.0.0.1:9001/slow","Flaky receiver":"http://127.0.0.1:9001/flaky"}'
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Refresh the interface, select a captured event, and choose a destination:

- **Practice receiver:** Returns 200, the body size, a SHA-256 hash of the bytes, and the event ID.
- **Unavailable receiver:** Returns 503. The attempt records an HTTP rejection.
- **Slow receiver:** Waits seven seconds. Hooksmith stops waiting after five seconds and records a timeout.
- **Flaky receiver:** Returns 503 twice per job, then 200. With three attempts selected, observe automatic recovery without clicking again. Its counters are in memory and reset when the practice receiver restarts.
- Stop the receiver and send again to observe a connection failure.

Each click creates one persistent job, with a configurable budget of one to five total attempts (default three). All deliveries of the same event carry the same `X-Hooksmith-Event-Id`, which a future receiver can use for deduplication. Each job also has a stable `X-Hooksmith-Job-Id` across its retries. The practice receiver does not deduplicate.

A timeout is ambiguous: a receiver may have processed the request even when Hooksmith did not receive its response. Do not assume that retrying is side-effect free.

Destinations are an operator-controlled mapping of names to exact URLs. The browser can select a configured name but cannot submit an arbitrary URL. Only configure receivers you control or have permission to call; local addresses are deliberately allowed for this local lab. This is not a public multi-user destination-validation system. Redirects are not followed, environment proxies are disabled, and original credentials/signatures are not forwarded. Avoid secrets in destination URLs, which are visible in the interface.

Jobs retain the destination URL authorized at enqueue time. Changing or removing that destination in the API configuration affects new jobs only; already queued jobs still use their saved URL.

## Queue, retries, and recovery

```text
queued → running → delivered
            │
            ├── temporary failure → retrying → running
            └── permanent failure or exhausted budget → failed
```

- The API saves a job and returns **202 Accepted**, before any delivery happens.
- A separate worker polls SQLite every 0.5 seconds and claims one due job at a time.
- Network errors, response-read errors, timeouts, HTTP 408, HTTP 429, and HTTP 5xx trigger retries. Complete 2xx responses finish the job successfully. Redirects and other 4xx responses stop it.
- Backoff doubles between attempts: 2, 4, 8, then 16 seconds. A five-second delivery timeout applies independently to each attempt. This local-lab policy does not yet implement jitter or `Retry-After`.
- Every completed attempt and its next job state are committed in one database transaction. Failed jobs stay visible for inspection; they are not silently deleted or automatically requeued.
- Workers claim jobs within an SQLite write transaction to prevent concurrent claims. Network requests happen outside that transaction.
- A claim has a 30-second lease and a unique token. If a worker crashes, another worker (or the restarted worker) records an unknown-outcome attempt after the lease expires and schedules a retry if budget remains. Interrupted attempts consume the budget.
- Results from an old claim cannot overwrite a recovered job. A crash after sending but before recording a result can still cause duplicate delivery. Receiver-side idempotency is needed for safe business side effects.

Try stopping the worker before queueing an event. The job stays queued through an API restart. Start the worker again and it picks up the saved job. To explore crash recovery, interrupt a slow delivery; allow 30 seconds for its lease to expire, plus the retry delay, after restarting the worker.

`GET /api/events/{event_id}/jobs` returns recent job states. `GET /api/events/{event_id}/attempts` returns attempt history, including `job_id` and `attempt_number`. Attempts created before this milestone retain null job references.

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
Queue delivery → FastAPI → SQLite job → 202 Accepted
Worker → due job → demo or HTTP receiver → saved attempt and job state
React → polls jobs and attempts → displays progress
```

- **React + TypeScript:** Inbox navigation, event inspection, and delivery history. Events refresh every 2.5 seconds; selected-event jobs and attempts refresh every second.
- **FastAPI + Pydantic:** HTTP routes, request validation, and automatically generated API documentation.
- **SQLite:** Persistent inboxes, raw event bodies, delivery jobs, and attempts in `backend/hooksmith.db`. Override its location with `HOOKSMITH_DB`.
- **Worker:** `app/worker.py` claims jobs, performs deliveries, schedules retries, and recovers expired claims. Queue state is persisted, rather than stored in an in-memory task.
- **HTTPX:** Sends original bytes to either the in-process demo receiver or an explicitly configured HTTP destination. Network delivery has a five-second overall deadline; response previews are limited to 16 KiB.
- **Vite:** Runs the frontend and proxies API/webhook requests to the backend, avoiding development CORS configuration.

Each replay creates a job; each execution of that job creates an attempt. Neither overwrites the captured event. The replay API returns HTTP 202 with a job, replacing the previous synchronous HTTP 201 attempt response. Inspect the job's `status` and the attempts' `status_code` and `error` fields for the delivery outcome.

Attempts include a destination name and an optional `error`. `status_code` is null when no response headers arrived. If reading a response fails after headers arrive, the status can be present together with an error; that is still a delivery error. Any complete 2xx response counts as delivered. Other statuses, including redirects, are shown as rejected. Existing databases are upgraded automatically while preserving their captured events and attempt history.

## Current scope

This is a single-user, local development application with a persistent queue and automatic retries. Bind all servers to loopback. It has no authentication, job cancellation, retention cleanup, receiver-side deduplication, or production deployment configuration yet. One worker executes one delivery at a time; SQLite keeps this milestone runnable without Redis.

Capture accepts POST requests up to 256 KiB. The interface shows the latest 100 events, jobs, and attempts per relevant view. Binary bodies are preserved exactly and exposed as base64 in the API; the UI uses a best-effort UTF-8 preview.

Authorization, cookie, proxy-authorization, and x-api-key headers are redacted before storage. Other headers and bodies can still contain sensitive information: use synthetic events. Replays forward only the original content-type and add an event ID, not credentials or webhook signatures. Incoming query parameters are not stored.

SQLite keeps setup small and supports atomic job claims for this local lab. PostgreSQL, versioned migrations, and operational monitoring are future foundations for larger workloads.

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

1. **Idempotency:** Demonstrate receiver-side duplicate handling and ambiguous timeout outcomes.
2. **Queue controls:** Job cancellation, failed-job requeue, jitter, and receiver-provided retry delays.
3. **Scenario builder:** Duplicate events, delayed delivery, and out-of-order delivery.
4. **Production foundations:** PostgreSQL migrations, authentication, workspace isolation, quotas, and retention.
5. **Observability:** Request tracing, delivery metrics, and shareable incident timelines.

Start with `replay()` in `backend/app/main.py` to see enqueueing, then follow `claim_job()`, `run_once()`, and `finish_job()` in `backend/app/worker.py`. `deliver()` in `main.py` performs one HTTP attempt. The jobs/attempts polling effect in `frontend/src/main.tsx` connects the persistent state to the interface.
