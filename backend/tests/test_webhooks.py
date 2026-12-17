import base64
import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from app.main import MAX_BODY_BYTES, app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOOKSMITH_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("HOOKSMITH_DESTINATIONS", "{}")
    with TestClient(app) as client:
        yield client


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
        response = client.post(
            f"/api/events/{event_id}/replay", json={"scenario": scenario}
        )
        assert response.status_code == 201
        assert response.json()["status_code"] == status
    history = client.get(f"/api/events/{event_id}/attempts").json()
    assert [attempt["status_code"] for attempt in history] == [200, 500]
    assert len(client.get(f"/api/inboxes/{inbox['id']}/events").json()) == 1


def test_binary_payload_preserved(client):
    inbox = client.post("/api/inboxes", json={"name": "Binary"}).json()
    body = b"\xff\x00\xfe"
    client.post(f"/hooks/{inbox['id']}", content=body)
    event = client.get(f"/api/inboxes/{inbox['id']}/events").json()[0]
    assert base64.b64decode(event["body_base64"]) == body
    replay = client.post(f"/api/events/{event['id']}/replay", json={}).json()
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
            self.send_response(302 if self.path == "/redirect" else 503 if self.path == "/fail" else 200)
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
    response = client.post(f"/api/events/{event_id}/replay", json={"destination": "practice"})
    assert response.status_code == 201
    attempt = response.json()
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
    attempt = client.post(
        f"/api/events/{event_id}/replay", json={"destination": "slow"}
    ).json()
    assert attempt["status_code"] is None
    assert "timed out" in attempt["error"]
    assert client.get(f"/api/events/{event_id}/attempts").json()[0] == attempt


def test_connection_failure_is_recorded(client, monkeypatch, receiver):
    url, _, server = receiver
    server.shutdown()
    server.server_close()
    monkeypatch.setenv("HOOKSMITH_DESTINATIONS", json.dumps({"offline": url + "/receive"}))
    event_id = captured_event(client)
    attempt = client.post(
        f"/api/events/{event_id}/replay", json={"destination": "offline"}
    ).json()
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
    attempt = client.post(f"/api/events/{event_id}/replay", json={}).json()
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
    assert history == [attempt]
    assert client.post(f"/api/events/{event_id}/replay", json={}).status_code == 201
