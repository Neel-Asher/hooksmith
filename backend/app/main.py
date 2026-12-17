"""Hooksmith's local API. Run from backend with uv run uvicorn app.main:app."""

import base64
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

MAX_BODY_BYTES = 256 * 1024
REDACTED_HEADERS = {"authorization", "cookie", "proxy-authorization", "x-api-key"}
app = FastAPI(title="Hooksmith", version="0.1.0")


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def database():
    path = Path(os.environ.get("HOOKSMITH_DB", "hooksmith.db"))
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        connection.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS inboxes (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, inbox_id TEXT NOT NULL REFERENCES inboxes(id),
                method TEXT NOT NULL, headers TEXT NOT NULL, body BLOB NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS attempts (
                id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(id),
                scenario TEXT NOT NULL, status_code INTEGER NOT NULL,
                duration_ms INTEGER NOT NULL, response_body TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
        """)
        yield connection
        connection.commit()
    finally:
        connection.close()


class InboxInput(BaseModel):
    name: str = Field(min_length=1, max_length=80, pattern=r"\S")


class ReplayInput(BaseModel):
    scenario: Literal["success", "failure"] = "success"


def event_dict(row):
    event = dict(row)
    body = bytes(event.pop("body"))
    event["body"] = body.decode("utf-8", errors="replace")
    event["body_base64"] = base64.b64encode(body).decode()
    event["size_bytes"] = len(body)
    event["headers"] = json.loads(event["headers"])
    return event


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/inboxes")
def list_inboxes():
    with database() as db:
        return [dict(row) for row in db.execute(
            "SELECT * FROM inboxes ORDER BY created_at DESC"
        )]


@app.post("/api/inboxes", status_code=201)
def create_inbox(payload: InboxInput):
    inbox = {"id": uuid4().hex, "name": payload.name.strip(), "created_at": now()}
    with database() as db:
        db.execute("INSERT INTO inboxes VALUES (:id, :name, :created_at)", inbox)
    return inbox


@app.post("/hooks/{inbox_id}", status_code=202)
async def capture(inbox_id: str, request: Request):
    with database() as db:
        if not db.execute("SELECT 1 FROM inboxes WHERE id = ?", (inbox_id,)).fetchone():
            raise HTTPException(404, "Inbox not found")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(413, "Webhook exceeds the 256 KiB limit")
    headers = {
        key: "[redacted]" if key.lower() in REDACTED_HEADERS else value
        for key, value in request.headers.items()
    }
    event_id = uuid4().hex
    with database() as db:
        db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)", (
            event_id, inbox_id, request.method, json.dumps(headers), bytes(body), now()
        ))
    return {"id": event_id, "accepted": True}


@app.get("/api/inboxes/{inbox_id}/events")
def list_events(inbox_id: str):
    with database() as db:
        if not db.execute("SELECT 1 FROM inboxes WHERE id = ?", (inbox_id,)).fetchone():
            raise HTTPException(404, "Inbox not found")
        return [event_dict(row) for row in db.execute(
            "SELECT * FROM events WHERE inbox_id = ? ORDER BY created_at DESC LIMIT 100",
            (inbox_id,),
        )]


@app.get("/api/events/{event_id}/attempts")
def list_attempts(event_id: str):
    with database() as db:
        if not db.execute("SELECT 1 FROM events WHERE id = ?", (event_id,)).fetchone():
            raise HTTPException(404, "Event not found")
        return [dict(row) for row in db.execute(
            "SELECT * FROM attempts WHERE event_id = ? ORDER BY created_at DESC LIMIT 100",
            (event_id,),
        )]


@app.post("/api/events/{event_id}/replay", status_code=201)
async def replay(event_id: str, payload: ReplayInput):
    with database() as db:
        event = db.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if event is None:
        raise HTTPException(404, "Event not found")
    # An in-process HTTP receiver makes the first lab deterministic and prevents SSRF.
    # Only content-type is forwarded; credentials and original signatures are not.
    content_type = json.loads(event["headers"]).get("content-type", "application/octet-stream")
    started = time.perf_counter()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://demo"
    ) as client:
        response = await client.post(
            f"/demo/receiver?scenario={payload.scenario}",
            content=bytes(event["body"]),
            headers={"content-type": content_type},
        )
    attempt = {
        "id": uuid4().hex, "event_id": event_id, "scenario": payload.scenario,
        "status_code": response.status_code,
        "duration_ms": round((time.perf_counter() - started) * 1000),
        "response_body": response.text, "created_at": now(),
    }
    with database() as db:
        db.execute(
            "INSERT INTO attempts VALUES (:id, :event_id, :scenario, :status_code, "
            ":duration_ms, :response_body, :created_at)", attempt
        )
    return attempt


@app.post("/demo/receiver")
async def demo_receiver(request: Request, scenario: Literal["success", "failure"] = "success"):
    body = await request.body()
    if scenario == "failure":
        return JSONResponse({"error": "Simulated receiver failure"}, status_code=500)
    return {"received_bytes": len(body), "message": "Webhook received"}
