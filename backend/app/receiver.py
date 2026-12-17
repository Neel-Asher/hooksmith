"""Separate practice receiver: uv run uvicorn app.receiver:app --port 9001."""

import asyncio
import hashlib

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI(title="Hooksmith practice receiver")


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
