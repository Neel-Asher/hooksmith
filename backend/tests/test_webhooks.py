import base64
import asyncio
import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.main import MAX_BODY_BYTES, app, database
from app.worker import claim_job, finish_job, run_once


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOOKSMITH_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("HOOKSMITH_DESTINATIONS", "{}")
    with TestClient(app) as client:
        yield client


def replay_once(client, event_id, **payload):
    response = client.post(
        f"/api/events/{event_id}/replay", json={"max_attempts": 1, **payload}
    )
    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    assert asyncio.run(run_once())
    return client.get(f"/api/events/{event_id}/attempts").json()[0]


def test_capture_replay_and_history(client):
    inbox = client.post("/api/inboxes", json={"name": "Payments"}).json()
    captured = client.post(
        f"/hooks/{inbox['id']}", content=b'{"type":"payment.completed"}',
        headers={"content-type": "application/json", "authorization": "Bearer secret"},
    )
    assert captured.status_code == 202
    events = client.get(f"/api/inboxes/{inbox['id']}/events").json()
    assert len(events) == 1
    assert events[0]["headers"]["authorization"] == "[redacted]"
    event_id = events[0]["id"]
    for scenario, status in [("failure", 500), ("success", 200)]:
        attempt = replay_once(client, event_id, scenario=scenario)
        assert attempt["status_code"] == status
    history = client.get(f"/api/events/{event_id}/attempts").json()
    assert [attempt["status_code"] for attempt in history] == [200, 500]
    assert len(client.get(f"/api/inboxes/{inbox['id']}/events").json()) == 1


def test_binary_payload_preserved(client):
    inbox = client.post("/api/inboxes", json={"name": "Binary"}).json()
    body = b"\xff\x00\xfe"
    client.post(f"/hooks/{inbox['id']}", content=body)
    event = client.get(f"/api/inboxes/{inbox['id']}/events").json()[0]
    assert base64.b64decode(event["body_base64"]) == body
    replay = replay_once(client, event["id"])
    assert '"received_bytes":3' in replay["response_body"]


def test_invalid_input_and_limits(client):
    assert client.post("/api/inboxes", json={"name": "  "}).status_code == 422
    assert client.post("/hooks/missing", json={}).status_code == 404
    assert client.post("/api/events/missing/replay", json={}).status_code == 404
    inbox = client.post("/api/inboxes", json={"name": "Limits"}).json()
    assert client.post(
        f"/hooks/{inbox['id']}", content=b"x" * (MAX_BODY_BYTES + 1)
    ).status_code == 413
    assert client.get(f"/api/inboxes/{inbox['id']}/events").json() == []


@pytest.fixture
def receiver():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, body, dict(self.headers)))
            if self.path == "/slow":
                time.sleep(0.2)
            status = {"/redirect": 302, "/fail": 503, "/bad": 400, "/limited": 429}.get(self.path, 200)
            if self.path == "/flaky" and len(received) < 3:
                status = 503
            self.send_response(status)
            self.send_header("Location", "/receive")
            self.end_headers()
            try:
                self.wfile.write(b"x" * 20000 if self.path == "/large" else b'{"received":true}')
            except BrokenPipeError:
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", received, server
    server.shutdown()
    server.server_close()
    thread.join()


def captured_event(client):
    inbox = client.post("/api/inboxes", json={"name": "Network"}).json()
    return client.post(
        f"/hooks/{inbox['id']}", content=b"\xff\x00test",
        headers={"authorization": "secret", "x-signature": "old-signature",
                 "content-type": "application/octet-stream"},
    ).json()["id"]


@pytest.mark.parametrize("path,status", [("/receive", 200), ("/fail", 503), ("/redirect", 302), ("/large", 200)])
def test_real_http_delivery(client, monkeypatch, receiver, path, status):
    url, received, _ = receiver
    monkeypatch.setenv("HOOKSMITH_DESTINATIONS", json.dumps({"practice": url + path}))
    event_id = captured_event(client)
    assert client.get("/api/destinations").json()[1] == {"id": "practice", "url": url + path}
    attempt = replay_once(client, event_id, destination="practice")
    assert attempt["status_code"] == status
    assert attempt["error"] is None
    assert attempt["destination"] == "practice"
    assert len(received) == 1  # Redirects must not be followed.
    assert received[0][1] == b"\xff\x00test"
    headers = {key.lower(): value for key, value in received[0][2].items()}
    assert headers["x-hooksmith-event-id"] == event_id
    assert headers["content-type"] == "application/octet-stream"
    assert "authorization" not in headers and "x-signature" not in headers
    if path == "/large":
        assert len(attempt["response_body"]) < 17000
        assert attempt["response_body"].endswith("[response truncated]")
    assert client.get(f"/api/events/{event_id}/attempts").json()[0] == attempt


def test_timeout_is_recorded(client, monkeypatch, receiver):
    url, _, _ = receiver
    monkeypatch.setenv("HOOKSMITH_DESTINATIONS", json.dumps({"slow": url + "/slow"}))
    monkeypatch.setattr("app.main.DELIVERY_TIMEOUT", 0.05)
    event_id = captured_event(client)
    attempt = replay_once(client, event_id, destination="slow")
    assert attempt["status_code"] is None
    assert "timed out" in attempt["error"]
    assert client.get(f"/api/events/{event_id}/attempts").json()[0] == attempt


def test_connection_failure_is_recorded(client, monkeypatch, receiver):
    url, _, server = receiver
    server.shutdown()
    server.server_close()
    monkeypatch.setenv("HOOKSMITH_DESTINATIONS", json.dumps({"offline": url + "/receive"}))
    event_id = captured_event(client)
    attempt = replay_once(client, event_id, destination="offline")
    assert attempt["status_code"] is None
    assert "Network delivery failed" in attempt["error"]


def test_unconfigured_destination_never_receives_request(client, receiver):
    url, received, _ = receiver
    event_id = captured_event(client)
    assert client.post(
        f"/api/events/{event_id}/replay", json={"destination": url + "/receive"}
    ).status_code == 422
    assert received == []
    assert client.get(f"/api/events/{event_id}/attempts").json() == []


def test_upgrade_preserves_existing_history(client, tmp_path):
    event_id = captured_event(client)
    attempt = replay_once(client, event_id)
    # Recreate the original schema to represent a pre-upgrade installation.
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.executescript("""
            ALTER TABLE attempts RENAME TO saved_attempts;
            CREATE TABLE attempts (
                id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(id),
                scenario TEXT NOT NULL, status_code INTEGER NOT NULL,
                duration_ms INTEGER NOT NULL, response_body TEXT NOT NULL, created_at TEXT NOT NULL
            );
            INSERT INTO attempts SELECT id, event_id, scenario, status_code,
                duration_ms, response_body, created_at FROM saved_attempts;
            DROP TABLE saved_attempts;
        """)
    history = client.get(f"/api/events/{event_id}/attempts").json()
    assert history == [{**attempt, "job_id": None, "attempt_number": None}]
    assert client.post(f"/api/events/{event_id}/replay", json={}).status_code == 202


def make_due(job_id):
    with database() as db:
        db.execute("UPDATE jobs SET next_attempt_at = 0 WHERE id = ?", (job_id,))


def test_queue_survives_api_restart_and_snapshots_destination(client, monkeypatch, receiver):
    url, received, _ = receiver
    monkeypatch.setenv("HOOKSMITH_DESTINATIONS", json.dumps({"practice": url + "/receive"}))
    event_id = captured_event(client)
    job = client.post(
        f"/api/events/{event_id}/replay", json={"destination": "practice"}
    ).json()
    assert job["attempt_count"] == 0
    assert received == []  # Enqueue never makes an outbound request.
    assert client.get(f"/api/events/{event_id}/attempts").json() == []
    monkeypatch.setenv("HOOKSMITH_DESTINATIONS", "{}")
    with TestClient(app) as restarted:
        assert restarted.get(f"/api/events/{event_id}/jobs").json()[0]["id"] == job["id"]
        assert asyncio.run(run_once())
        result = restarted.get(f"/api/events/{event_id}/jobs").json()[0]
    assert result["status"] == "delivered"
    assert received[0][0] == "/receive"


def test_retry_backoff_then_success(client, monkeypatch, receiver):
    url, received, _ = receiver
    monkeypatch.setenv("HOOKSMITH_DESTINATIONS", json.dumps({"flaky": url + "/flaky"}))
    event_id = captured_event(client)
    job = client.post(
        f"/api/events/{event_id}/replay", json={"destination": "flaky"}
    ).json()
    for number in (1, 2, 3):
        assert asyncio.run(run_once())
        state = client.get(f"/api/events/{event_id}/jobs").json()[0]
        assert state["attempt_count"] == number
        if number < 3:
            assert state["status"] == "retrying"
            assert 2 ** number - 0.5 < state["next_attempt_at"] - time.time() <= 2 ** number
            assert not asyncio.run(run_once())  # Cannot deliver before scheduled time.
            make_due(job["id"])
    assert state["status"] == "delivered"
    assert state["last_error"] is None
    assert not asyncio.run(run_once())
    attempts = client.get(f"/api/events/{event_id}/attempts").json()
    assert [item["status_code"] for item in reversed(attempts)] == [503, 503, 200]
    assert {item["job_id"] for item in attempts} == {job["id"]}
    for _, body, headers in received:
        assert body == b"\xff\x00test"
        assert headers["x-hooksmith-event-id"] == event_id
        assert headers["x-hooksmith-job-id"] == job["id"]


@pytest.mark.parametrize("path,expected_count", [("/fail", 3), ("/limited", 3), ("/bad", 1), ("/redirect", 1)])
def test_retry_budget_and_terminal_responses(client, monkeypatch, receiver, path, expected_count):
    url, received, _ = receiver
    monkeypatch.setenv("HOOKSMITH_DESTINATIONS", json.dumps({"target": url + path}))
    event_id = captured_event(client)
    job = client.post(
        f"/api/events/{event_id}/replay", json={"destination": "target"}
    ).json()
    for _ in range(expected_count):
        assert asyncio.run(run_once())
        make_due(job["id"])
    assert not asyncio.run(run_once())
    state = client.get(f"/api/events/{event_id}/jobs").json()[0]
    assert state["status"] == "failed"
    assert state["attempt_count"] == expected_count
    assert len(received) == expected_count


def test_only_one_worker_claims_a_job(client):
    event_id = captured_event(client)
    client.post(f"/api/events/{event_id}/replay", json={})
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda _: claim_job(), range(2)))
    assert sum(job is not None for job in claims) == 1


@pytest.mark.parametrize("max_attempts", [1, 3])
def test_expired_lease_recovery_and_stale_result_rejection(client, max_attempts):
    event_id = captured_event(client)
    job = client.post(
        f"/api/events/{event_id}/replay", json={"max_attempts": max_attempts}
    ).json()
    stale = claim_job()
    assert stale["id"] == job["id"]
    assert claim_job() is None  # Active leases are not reclaimed.
    with database() as db:
        db.execute("UPDATE jobs SET lease_until = 0 WHERE id = ?", (job["id"],))
    assert claim_job() is None  # Recovery schedules a retry with backoff.
    history = client.get(f"/api/events/{event_id}/attempts").json()
    assert len(history) == 1 and "outcome is unknown" in history[0]["error"]
    state = client.get(f"/api/events/{event_id}/jobs").json()[0]
    assert state["status"] == ("failed" if max_attempts == 1 else "retrying")
    assert not finish_job(stale, {"status_code": 200, "error": None})
    if max_attempts > 1:
        make_due(job["id"])
        assert asyncio.run(run_once())
        state = client.get(f"/api/events/{event_id}/jobs").json()[0]
        assert state["status"] == "delivered" and state["attempt_count"] == 2
    else:
        assert not asyncio.run(run_once())


def test_retry_budget_validation(client):
    event_id = captured_event(client)
    for value in (0, 6):
        assert client.post(
            f"/api/events/{event_id}/replay", json={"max_attempts": value}
        ).status_code == 422
    assert client.get("/api/events/missing/jobs").status_code == 404
