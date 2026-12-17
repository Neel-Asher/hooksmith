import base64

import pytest
from fastapi.testclient import TestClient

from app.main import MAX_BODY_BYTES, app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOOKSMITH_DB", str(tmp_path / "test.db"))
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
