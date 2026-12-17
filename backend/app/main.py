"""Hooksmith's local API. Run from backend with uv run uvicorn app.main:app."""

import base64
import asyncio
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

MAX_BODY_BYTES = 256 * 1024
REDACTED_HEADERS = {"authorization", "cookie", "proxy-authorization", "x-api-key"}
app = FastAPI(title="Hooksmith", version="0.1.0")
MAX_RESPONSE_BYTES = 16 * 1024
DELIVERY_TIMEOUT = 5


def destinations():
    """Only the operator can configure exact destination URLs; clients select IDs."""
    configured = json.loads(os.environ.get("HOOKSMITH_DESTINATIONS", "{}"))
    if not isinstance(configured, dict):
        raise ValueError("HOOKSMITH_DESTINATIONS must be a JSON object")
    for name, url in configured.items():
        if not isinstance(url, str) or not name.strip() or name == "demo":
            raise ValueError("Destination names must be nonempty and cannot be 'demo'")
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.fragment):
            raise ValueError("Destinations must be HTTP(S) URLs without credentials or fragments")
    return configured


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
                scenario TEXT NOT NULL, status_code INTEGER,
                duration_ms INTEGER NOT NULL, response_body TEXT NOT NULL,
                created_at TEXT NOT NULL, destination TEXT NOT NULL DEFAULT 'demo',
                error TEXT
            );
        """)
        # Upgrade the original schema atomically, preserving existing replay history.
        connection.execute("BEGIN IMMEDIATE")
        if "destination" not in {
            row["name"] for row in connection.execute("PRAGMA table_info(attempts)")
        }:
            connection.execute("""
                CREATE TABLE attempts_new (
                    id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(id),
                    scenario TEXT NOT NULL, status_code INTEGER,
                    duration_ms INTEGER NOT NULL, response_body TEXT NOT NULL,
                    created_at TEXT NOT NULL, destination TEXT NOT NULL DEFAULT 'demo',
                    error TEXT
                )
            """)
            connection.execute("""
                INSERT INTO attempts_new
                (id, event_id, scenario, status_code, duration_ms, response_body, created_at)
                SELECT id, event_id, scenario, status_code, duration_ms, response_body, created_at
                FROM attempts
            """)
            connection.execute("DROP TABLE attempts")
            connection.execute("ALTER TABLE attempts_new RENAME TO attempts")
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(attempts)")}
        if "job_id" not in columns:
            connection.execute("ALTER TABLE attempts ADD COLUMN job_id TEXT")
            connection.execute("ALTER TABLE attempts ADD COLUMN attempt_number INTEGER")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(id),
                destination TEXT NOT NULL, target_url TEXT NOT NULL, scenario TEXT NOT NULL,
                status TEXT NOT NULL, attempt_count INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL, next_attempt_at REAL NOT NULL,
                lease_until REAL, claim_token TEXT, last_error TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )
        """)
        connection.execute("CREATE INDEX IF NOT EXISTS jobs_due ON jobs(status, next_attempt_at)")
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS attempt_per_job
            ON attempts(job_id, attempt_number)
        """)
        connection.commit()
        yield connection
        connection.commit()
    finally:
        connection.close()


class InboxInput(BaseModel):
    name: str = Field(min_length=1, max_length=80, pattern=r"\S")


class ReplayInput(BaseModel):
    scenario: Literal["success", "failure"] = "success"
    destination: str = "demo"
    max_attempts: int = Field(default=3, ge=1, le=5)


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


@app.get("/api/destinations")
def list_destinations():
    return [{"id": "demo", "url": None}] + [
        {"id": name, "url": url} for name, url in destinations().items()
    ]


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


@app.get("/api/events/{event_id}/jobs")
def list_jobs(event_id: str):
    with database() as db:
        if not db.execute("SELECT 1 FROM events WHERE id = ?", (event_id,)).fetchone():
            raise HTTPException(404, "Event not found")
        return [public_job(dict(row)) for row in db.execute(
            "SELECT * FROM jobs WHERE event_id = ? ORDER BY created_at DESC LIMIT 100",
            (event_id,),
        )]


def public_job(job):
    return {key: value for key, value in job.items() if key not in {"claim_token", "lease_until"}}


@app.post("/api/events/{event_id}/replay", status_code=202)
def replay(event_id: str, payload: ReplayInput):
    with database() as db:
        event = db.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if event is None:
        raise HTTPException(404, "Event not found")
    configured = destinations()
    if payload.destination != "demo" and payload.destination not in configured:
        raise HTTPException(422, "Destination is not configured")
    if payload.destination != "demo" and payload.scenario != "success":
        raise HTTPException(422, "Failure simulation is only available for the built-in demo")
    timestamp = now()
    job = {
        "id": uuid4().hex, "event_id": event_id, "destination": payload.destination,
        "target_url": (f"http://demo/demo/receiver?scenario={payload.scenario}"
                       if payload.destination == "demo" else configured[payload.destination]),
        "scenario": payload.scenario, "status": "queued", "attempt_count": 0,
        "max_attempts": payload.max_attempts, "next_attempt_at": time.time(),
        "lease_until": None, "claim_token": None, "last_error": None,
        "created_at": timestamp, "updated_at": timestamp,
    }
    with database() as db:
        db.execute("""
            INSERT INTO jobs VALUES (
                :id, :event_id, :destination, :target_url, :scenario, :status,
                :attempt_count, :max_attempts, :next_attempt_at, :lease_until,
                :claim_token, :last_error, :created_at, :updated_at
            )
        """, job)
    return public_job(job)


async def deliver(job, event):
    """Make one bounded delivery. The worker owns persistence and retries."""
    # Never forward original credentials/signatures or follow redirects.
    content_type = json.loads(event["headers"]).get("content-type", "application/octet-stream")
    started = time.perf_counter()
    status_code, response_body, error = None, "", None
    is_demo = job["destination"] == "demo"
    try:
        async with asyncio.timeout(DELIVERY_TIMEOUT):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app) if is_demo else None,
                timeout=DELIVERY_TIMEOUT, follow_redirects=False, trust_env=False,
            ) as client:
                async with client.stream(
                    "POST", job["target_url"], content=bytes(event["body"]),
                    headers={"content-type": content_type,
                             "x-hooksmith-event-id": event["id"],
                             "x-hooksmith-job-id": job["id"]},
                ) as response:
                    status_code = response.status_code
                    preview = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=4096):
                        preview.extend(chunk[:MAX_RESPONSE_BYTES + 1 - len(preview)])
                        if len(preview) > MAX_RESPONSE_BYTES:
                            break
                    response_body = bytes(preview[:MAX_RESPONSE_BYTES]).decode("utf-8", errors="replace")
                    if len(preview) > MAX_RESPONSE_BYTES:
                        response_body += "\n[response truncated]"
    except (TimeoutError, httpx.TimeoutException):
        error = "Delivery timed out after 5 seconds; the receiver may still have processed it."
    except httpx.RequestError:
        error = "Network delivery failed; check that the receiver is running and reachable."
    return {
        "id": uuid4().hex, "event_id": event["id"], "scenario": job["scenario"],
        "status_code": status_code,
        "duration_ms": round((time.perf_counter() - started) * 1000),
        "response_body": response_body, "created_at": now(),
        "destination": job["destination"], "error": error,
        "job_id": job["id"], "attempt_number": job["attempt_count"],
    }


@app.post("/demo/receiver")
async def demo_receiver(request: Request, scenario: Literal["success", "failure"] = "success"):
    body = await request.body()
    if scenario == "failure":
        return JSONResponse({"error": "Simulated receiver failure"}, status_code=500)
    return {"received_bytes": len(body), "message": "Webhook received"}
