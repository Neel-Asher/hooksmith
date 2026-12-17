"""Persistent delivery worker. Run from backend: uv run python -m app.worker."""

import asyncio
import logging
import time
from uuid import uuid4

from app.main import database, deliver, now

LEASE_SECONDS = 30
POLL_SECONDS = 0.5
logger = logging.getLogger("hooksmith.worker")


def retry_delay(attempt_count):
    return 2 ** attempt_count  # 2s, 4s, 8s, 16s between attempts.


def save_attempt(db, attempt):
    db.execute("""
        INSERT INTO attempts (
            id, event_id, scenario, status_code, duration_ms, response_body,
            created_at, destination, error, job_id, attempt_number
        ) VALUES (
            :id, :event_id, :scenario, :status_code, :duration_ms, :response_body,
            :created_at, :destination, :error, :job_id, :attempt_number
        )
    """, attempt)


def claim_job():
    """An SQLite write transaction prevents two workers claiming the same job."""
    timestamp = time.time()
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        expired = db.execute(
            "SELECT * FROM jobs WHERE status = 'running' AND lease_until <= ?",
            (timestamp,),
        ).fetchall()
        for job in expired:
            error = "Worker lease expired; delivery outcome is unknown and may be duplicated."
            save_attempt(db, {
                "id": uuid4().hex, "event_id": job["event_id"], "scenario": job["scenario"],
                "status_code": None, "duration_ms": 0, "response_body": "",
                "created_at": now(), "destination": job["destination"], "error": error,
                "job_id": job["id"], "attempt_number": job["attempt_count"],
            })
            status = "failed" if job["attempt_count"] >= job["max_attempts"] else "retrying"
            db.execute("""
                UPDATE jobs SET status = ?, lease_until = NULL, claim_token = NULL,
                next_attempt_at = ?, last_error = ?, updated_at = ? WHERE id = ?
            """, (status, timestamp + retry_delay(job["attempt_count"]), error, now(), job["id"]))
        row = db.execute("""
            SELECT * FROM jobs WHERE status IN ('queued', 'retrying')
            AND next_attempt_at <= ? ORDER BY next_attempt_at, created_at LIMIT 1
        """, (timestamp,)).fetchone()
        if row is None:
            return None
        job = dict(row)
        job.update(status="running", attempt_count=job["attempt_count"] + 1,
                   lease_until=timestamp + LEASE_SECONDS, claim_token=uuid4().hex)
        db.execute("""
            UPDATE jobs SET status = :status, attempt_count = :attempt_count,
            lease_until = :lease_until, claim_token = :claim_token, updated_at = :updated_at
            WHERE id = :id
        """, {**job, "updated_at": now()})
        return job


def finish_job(job, attempt):
    """Persist the attempt and next state together; reject results from stale workers."""
    delivered = not attempt["error"] and 200 <= (attempt["status_code"] or 0) < 300
    retryable = bool(attempt["error"]) or attempt["status_code"] in {408, 429} or (
        attempt["status_code"] is not None and 500 <= attempt["status_code"] < 600
    )
    status = ("delivered" if delivered else
              "retrying" if retryable and job["attempt_count"] < job["max_attempts"] else "failed")
    error = None if delivered else attempt["error"] or f"Receiver returned HTTP {attempt['status_code']}"
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute(
            "SELECT claim_token, status FROM jobs WHERE id = ?", (job["id"],)
        ).fetchone()
        if current is None or current["status"] != "running" or current["claim_token"] != job["claim_token"]:
            return False
        save_attempt(db, attempt)
        db.execute("""
            UPDATE jobs SET status = ?, next_attempt_at = ?, lease_until = NULL,
            claim_token = NULL, last_error = ?, updated_at = ? WHERE id = ?
        """, (status, time.time() + retry_delay(job["attempt_count"]), error, now(), job["id"]))
    logger.info("Job %s attempt %s → %s", job["id"], job["attempt_count"], status)
    return True


async def run_once():
    job = claim_job()
    if job is None:
        return False
    with database() as db:
        event = db.execute("SELECT * FROM events WHERE id = ?", (job["event_id"],)).fetchone()
    attempt = await deliver(job, event)
    finish_job(job, attempt)
    return True


async def run():
    logger.info("Worker started; polling for persisted delivery jobs")
    while True:
        try:
            if await run_once():
                continue
        except Exception:
            # A claimed job remains recoverable through its lease after an unexpected error.
            logger.exception("Worker iteration failed; any unfinished job will be recovered")
        await asyncio.sleep(POLL_SECONDS)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("Worker stopped; unfinished jobs recover after their leases expire")
