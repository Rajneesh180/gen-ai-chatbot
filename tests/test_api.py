import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from backend import main


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(main, "_QUERY_LOG_PATH", tmp_path / "query_log.jsonl")
    monkeypatch.setattr(main, "_FEEDBACK_PATH", tmp_path / "feedback.jsonl")
    monkeypatch.setattr(main, "_rate_limiter", main.RateLimiter())
    return TestClient(main.app)


def test_quota_reservation_is_atomic():
    limiter = main.RateLimiter(max_per_minute=10, max_per_day=100)
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(lambda _: limiter.reserve(), range(100)))
    assert results.count(None) == 10
    assert limiter.usage["requests_this_minute"] == 10


@pytest.mark.parametrize("payload", [
    {"query": " "}, {"query": "x" * 2001},
    {"query": "test", "history": [["a", "b"]] * 5},
    {"query": "test", "history": [["a"]]},
])
def test_invalid_chat(client, payload):
    assert client.post("/api/chat", json=payload).status_code == 422


def test_admin_defaults_to_denied(client, monkeypatch):
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    assert client.post("/api/admin/reingest").status_code == 403
    monkeypatch.setenv("ADMIN_TOKEN", "fixture-only")
    assert client.get("/api/admin/reingest/status").status_code == 403
    assert client.get("/api/admin/reingest/status", headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert client.get("/api/admin/reingest/status", headers={"Authorization": "Bearer fixture-only"}).status_code == 200


def test_private_queries_not_exposed(client):
    secret = "private-unique-query"
    main._QUERY_LOG_PATH.write_text(json.dumps({"query": secret, "top_source": "Values"}) + "\n")
    assert secret not in client.get("/api/admin/analytics").text
    assert client.get("/api/suggest", params={"q": secret}).json() == {"suggestions": []}


def test_feedback_does_not_store_text(client):
    assert client.post("/api/feedback", json={"query": "private", "answer": "private", "rating": "up"}).status_code == 200
    assert "private" not in main._FEEDBACK_PATH.read_text()
    assert client.post("/api/feedback", json={"query": "", "answer": "", "rating": "bad"}).status_code == 422


def test_malformed_metadata():
    for bad in ["[]", "null", "false", '{"confidence":999,"answer_type":[],"guardrail_note":5}']:
        r = main._parse_llm_response("<<<META>>>" + bad + "<<<END_META>>>answer<<<SUGGESTIONS>>>{}<<<END_SUGGESTIONS>>>")
        assert r["answer"] == "answer"
        assert r["metadata"]["confidence"] == -1
        assert r["suggestions"] == []
    assert main._parse_llm_response("answer<<<SUGGESTIONS>>>[")["answer"] == "answer"


def test_chat_protocol_without_external_provider(client, monkeypatch):
    monkeypatch.setattr(main, "retrieve", lambda q: [{"text":"Example", "page_title":"Values", "source_url":"https://handbook.gitlab.com/handbook/values/"}])
    monkeypatch.setattr(main, "generate_stream", lambda prompt: iter(['<<<META>>>{"confidence":90,"answer_type":"factual"}<<<END_META>>>', 'Example answer', '<<<SUGGESTIONS>>>["More?"]<<<END_SUGGESTIONS>>>']))
    r = client.post("/api/chat", json={"query":"private example"})
    assert r.status_code == 200
    events = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
    assert [e["type"] for e in events] == ["sources","retrieval_details","metadata","content","suggestions","done"]
    assert events[3]["text"] == "Example answer"
    assert "private example" not in main._QUERY_LOG_PATH.read_text()
