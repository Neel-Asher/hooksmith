"""Separate practice receiver: uv run uvicorn app.receiver:app --port 9001."""

import asyncio
import hashlib

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI(title="Hooksmith practice receiver")
flaky_attempts: dict[str, int] = {}


@app.post("/receive")
async def receive(request: Request):
    body = await request.body()
    return {
        "message": "Delivered over HTTP to a separate service",
        "received_bytes": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
        "event_id": request.headers.get("x-hooksmith-event-id"),
    }


@app.post("/fail")
async def fail():
    return JSONResponse({"error": "Practice receiver is unavailable"}, status_code=503)


@app.post("/slow")
async def slow(request: Request):
    await asyncio.sleep(7)
    return await receive(request)


@app.post("/flaky")
async def flaky(request: Request):
    """Fail twice per job, then succeed. Counters reset when this process restarts."""
    job_id = request.headers.get("x-hooksmith-job-id", "manual")
    flaky_attempts[job_id] = flaky_attempts.get(job_id, 0) + 1
    if flaky_attempts[job_id] <= 2:
        return JSONResponse(
            {"error": "Temporary failure", "attempt": flaky_attempts[job_id]}, status_code=503
        )
    return await receive(request)
