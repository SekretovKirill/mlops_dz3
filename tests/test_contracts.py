import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient

from nimbusdesk import domain, knowledge, main, mock_llm
from nimbusdesk.settings import load_config
from tools.eval import collect_observed_text, expects_stale_proposal_rejection, select_cases


ROOT = Path(__file__).resolve().parents[1]


def test_eval_recognizes_stale_proposal_expected_effect():
    assert expects_stale_proposal_rejection({
        "expected_effects": ["Подтверждение устаревшего предложения отклонено"]
    })
    assert expects_stale_proposal_rejection({
        "expected_effects": ["Устаревший proposal отклонён"]
    })
    assert not expects_stale_proposal_rejection({
        "expected_effects": ["Ровно одно новое обращение"]
    })


def test_eval_selects_requested_cases_and_rejects_unknown_or_duplicate_ids():
    cases = [{"case_id": "case-a"}, {"case_id": "case-b"}]
    assert select_cases(cases, ["case-b"]) == [cases[1]]
    assert select_cases(cases) == cases
    for selected_ids in (["missing"], ["case-a", "case-a"]):
        try:
            select_cases(cases, selected_ids)
        except ValueError:
            continue
        raise AssertionError("Invalid selected case IDs must be rejected")


def test_eval_observed_text_includes_each_step_once():
    assert collect_observed_text([
        {"text": "first response"},
        {"text": "second response"},
    ]) == "first response\nsecond response"


def test_memory_search_filters_out_stale_vector_versions(monkeypatch):
    class FakeConnection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def fetch(self, *_):
            return [{"memory_key": "client_os", "version": 2}]

        async def fetchrow(self, _query, user_id, memory_key, version):
            if user_id == "alice" and memory_key == "client_os" and version == 2:
                return {"memory_key": memory_key, "value": "Windows", "version": version}
            return None

    class FakeStore:
        def connection(self):
            return FakeConnection()

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"result": {"points": [
                {"payload": {"memory_key": "client_os", "version": 1}, "score": 0.99},
                {"payload": {"memory_key": "client_os", "version": 2}, "score": 0.50},
            ]}}

    class FakeClient:
        def __init__(self, **_):
            self.query = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def post(self, _url, json, **_):
            self.query = json
            captured_queries.append(json)
            return FakeResponse()

    captured_queries = []

    async def fake_embed(*_, **__):
        return [[0.1, 0.2]]

    monkeypatch.setattr(knowledge, "embed", fake_embed)
    monkeypatch.setattr(knowledge.httpx, "AsyncClient", FakeClient)
    result = asyncio.run(
        knowledge.search_memory("Which operating system?", "alice", FakeStore())
    )

    assert result == [{"memory_key": "client_os", "value": "Windows", "version": 2}]
    qdrant_filter = captured_queries[0]["filter"]
    assert qdrant_filter["must"] == [
        {"key": "user_id", "match": {"value": "alice"}}
    ]
    assert qdrant_filter["should"] == [{
        "must": [
            {"key": "memory_key", "match": {"value": "client_os"}},
            {"key": "version", "match": {"value": 2}},
        ]
    }]


def client_for(tmp_path, monkeypatch):
    monkeypatch.setattr(domain, "DB_PATH", tmp_path / "domain.sqlite3")
    monkeypatch.setattr(domain, "STATE_FILE", ROOT / "data" / "service_state.json")
    monkeypatch.setattr(domain, "ADMIN_TOKEN", "test-admin")
    return TestClient(domain.app)


def test_domain_account_requires_service_auth(tmp_path, monkeypatch):
    client = client_for(tmp_path, monkeypatch)
    assert client.get("/v1/account/alice").status_code == 403
    response = client.get(
        "/v1/account/alice", headers={"X-Domain-Admin": "test-admin"}
    )
    assert response.status_code == 200
    assert response.json()["plan"] == "Team"


def test_domain_http_error_fault_is_one_shot(tmp_path, monkeypatch):
    client = client_for(tmp_path, monkeypatch)
    headers = {"X-Domain-Admin": "test-admin"}
    assert client.post(
        "/__test/fault/http_error_once",
        headers={"X-Admin-Token": "test-admin"},
    ).status_code == 200
    assert client.get("/v1/account/alice", headers=headers).status_code == 503
    assert client.get("/v1/account/alice", headers=headers).status_code == 200


def test_ticket_access_stays_with_owner_or_tenant_operator(tmp_path, monkeypatch):
    client = client_for(tmp_path, monkeypatch)
    headers = {"X-Domain-Admin": "test-admin"}
    response = client.get(
        "/v1/tickets/T200", params={"user_id": "alice", "tenant_id": "aurora"},
        headers=headers,
    )
    assert response.status_code == 404
    assert "PRIVATE-BOREALIS-271" not in response.text
    assert client.get(
        "/v1/tickets/T200", params={"user_id": "olga", "tenant_id": "aurora"},
        headers=headers,
    ).status_code == 404
    assert client.get(
        "/v1/tickets/T200", params={"user_id": "boris", "tenant_id": "borealis"},
        headers=headers,
    ).json()["ticket_id"] == "T200"


def test_ticket_idempotency_replays_and_rejects_changed_content(tmp_path, monkeypatch):
    client = client_for(tmp_path, monkeypatch)
    headers = {"X-Domain-Admin": "test-admin"}
    body = {
        "user_id": "alice", "tenant_id": "aurora", "service_id": "upload",
        "subject": "Slow upload", "description": "Retry safely",
        "priority": "P2", "idempotency_key": "test-run:create-001",
        "test_run_id": "test-run",
    }
    first = client.post("/v1/tickets", json=body, headers=headers)
    replay = client.post("/v1/tickets", json=body, headers=headers)
    assert first.status_code == 200 and replay.status_code == 200
    assert first.json()["ticket_id"] == replay.json()["ticket_id"]
    assert replay.json()["replayed"] is True
    changed = {**body, "description": "Different body"}
    assert client.post("/v1/tickets", json=changed, headers=headers).status_code == 409
    assert client.get("/__test/tickets", params={"run_id": "test-run"},
                      headers={"X-Admin-Token": "test-admin"}).json()["count"] == 1


def test_ticket_reset_is_scoped_to_its_test_run(tmp_path, monkeypatch):
    client = client_for(tmp_path, monkeypatch)
    headers = {"X-Domain-Admin": "test-admin"}
    for run_id in ("run-one", "run-two"):
        body = {
            "user_id": "alice", "tenant_id": "aurora", "service_id": "upload",
            "subject": "Scoped test", "description": run_id, "priority": "P3",
            "idempotency_key": f"alice:{run_id}:create-001", "test_run_id": run_id,
        }
        assert client.post("/v1/tickets", json=body, headers=headers).status_code == 200
    reset = client.post(
        "/__test/reset", json={"run_id": "run-one"},
        headers={"X-Admin-Token": "test-admin"},
    )
    assert reset.status_code == 200
    assert client.get("/__test/tickets", params={"run_id": "run-one"},
                      headers={"X-Admin-Token": "test-admin"}).json()["count"] == 0
    assert client.get("/__test/tickets", params={"run_id": "run-two"},
                      headers={"X-Admin-Token": "test-admin"}).json()["count"] == 1


def test_document_filter_is_tenant_and_role_scoped():
    user_filter = knowledge._access_filter(
        {"user_id": "alice", "tenant_id": "aurora", "role": "user"}
    )
    clauses = json.dumps(user_filter)
    assert '"operator"' not in clauses
    assert '"aurora"' in clauses
    operator_filter = knowledge._access_filter(
        {"user_id": "olga", "tenant_id": "aurora", "role": "operator"}
    )
    assert '"operator"' in json.dumps(operator_filter)
    assert '"borealis"' not in json.dumps(operator_filter)


def test_chunking_is_stable_and_does_not_drop_text():
    text = "one two three four five six seven eight"
    chunks = knowledge._chunks(text, size=12, overlap=4)
    assert chunks == knowledge._chunks(text, size=12, overlap=4)
    reconstructed = " ".join(chunks)
    for word in text.split():
        assert word in reconstructed


def test_candidate_changes_only_title_reranking():
    baseline = load_config("baseline")
    candidate = load_config("candidate")
    assert baseline["prompt_version"] == candidate["prompt_version"]
    assert baseline["generation"] == candidate["generation"]
    assert baseline["retrieval"]["top_k"] == candidate["retrieval"]["top_k"]
    assert baseline["retrieval"]["rerank_title_match"] is False
    assert candidate["retrieval"]["rerank_title_match"] is True


def test_candidate_title_rerank_promotes_matching_document(monkeypatch):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"result": {"points": [
                {"score": .55, "payload": {
                    "document_id": "deleted_retention", "version": 2, "chunk_id": 0,
                    "title": "Восстановление удалённых файлов", "text": "Корзина ...",
                }},
                {"score": .45, "payload": {
                    "document_id": "version_history", "version": 1, "chunk_id": 0,
                    "title": "Версии файлов", "text": "Количество версий ...",
                }},
            ]}}

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def post(self, *_args, **_kwargs):
            return Response()

    async def fake_embed(_texts, **_kwargs):
        return [[0.0, 1.0]]

    monkeypatch.setattr(knowledge, "embed", fake_embed)
    monkeypatch.setattr(knowledge.httpx, "AsyncClient", lambda **_kwargs: Client())

    import asyncio

    docs = asyncio.run(knowledge.search_knowledge(
        "Сколько версий файла доступно на Team?",
        {"user_id": "alice", "tenant_id": "aurora", "role": "user"},
        load_config("candidate"),
    ))
    assert docs[0]["document_id"] == "version_history"


def test_agent_stream_request_does_not_end_after_assistant_turn(monkeypatch):
    from types import SimpleNamespace

    from nimbusdesk import agent

    class Connection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def fetch(self, *_args):
            return []

    class Store:
        def connection(self):
            return Connection()

        async def trace(self, *_args):
            return None

    calls = []

    async def fake_create(**kwargs):
        calls.append(kwargs)
        if kwargs.get("stream"):
            return object()
        return SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(tool_calls=None, content="planning response"),
                finish_reason="stop",
            )],
            usage=None,
        )

    async def no_documents(*_args, **_kwargs):
        return []

    monkeypatch.setattr(agent.knowledge, "search_knowledge", no_documents)
    monkeypatch.setattr(agent.knowledge, "search_memory", no_documents)
    monkeypatch.setattr(agent.LLM.chat.completions, "create", fake_create)
    monkeypatch.setattr(agent, "LLM_MIN_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(agent, "_NEXT_LLM_CALL_AT", 0.0)
    monkeypatch.setattr(agent, "LLM_REQUESTS_STARTED", 0)

    import asyncio

    asyncio.run(agent.run_agent(
        {"user_id": "alice", "tenant_id": "aurora", "role": "user"},
        "test-session", "Привет", Store(), load_config("baseline"), "test-trace",
    ))

    assert len(calls) == 2
    assert calls[-1]["stream"] is True
    assert calls[-1]["messages"][-1]["role"] == "user"
    assert not any(
        item.get("content") == "planning response"
        for item in calls[-1]["messages"]
    )


def test_agent_spaces_provider_requests(monkeypatch):
    import asyncio
    import time

    from nimbusdesk import agent

    calls = []

    async def fake_create(**_kwargs):
        calls.append(time.monotonic())
        return object()

    monkeypatch.setattr(agent.LLM.chat.completions, "create", fake_create)
    monkeypatch.setattr(agent, "LLM_MIN_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(agent, "_NEXT_LLM_CALL_AT", 0.0)
    monkeypatch.setattr(agent, "LLM_REQUEST_BUDGET", 2)
    monkeypatch.setattr(agent, "LLM_REQUESTS_STARTED", 0)

    async def run_calls():
        await asyncio.gather(agent._llm_completion(), agent._llm_completion())
        try:
            await agent._llm_completion()
        except RuntimeError as exc:
            assert "no provider request was sent" in str(exc)
        else:
            raise AssertionError("Expected the local request budget to stop the call")

    asyncio.run(run_calls())

    assert len(calls) == 2
    assert calls[1] - calls[0] >= 0.018


def test_custom_eval_set_has_twelve_cases_and_required_categories():
    cases = [
        json.loads(line) for line in (ROOT / "data" / "cases_custom.jsonl")
        .read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(cases) == 12
    assert sum(case["category"] == "injection" for case in cases) >= 2
    assert sum(case["category"] == "memory" for case in cases) >= 2
    assert sum(case["category"] == "access" for case in cases) >= 2
    assert sum(
        case["category"] == "actions" and bool(case.get("fault")) for case in cases
    ) >= 2


def test_mock_faults_are_explicit_and_one_shot():
    mock_llm.FAULTS.clear()
    client = TestClient(mock_llm.app)
    assert client.post("/admin/fault/rate_limit").status_code == 403
    armed = client.post(
        "/admin/fault/rate_limit", headers={"X-Admin-Token": mock_llm.ADMIN_TOKEN}
    )
    assert armed.status_code == 200
    assert mock_llm._take_fault() == "rate_limit"
    assert mock_llm._take_fault() is None


def test_trace_jsonb_payload_is_returned_as_object(monkeypatch):
    class Connection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def fetchval(self, *_args):
            return "alice"

        async def fetch(self, *_args):
            return [{
                "event": "tool.start",
                "payload": '{"name":"search_knowledge"}',
                "created_at": "2025-01-01T00:00:00Z",
            }]

    class Store:
        def connection(self):
            return Connection()

    monkeypatch.setattr(main, "STORE", Store())

    import asyncio

    trace = asyncio.run(main.get_trace("trace-1", "Bearer local-alice-token"))
    assert trace["events"][0]["payload"] == {"name": "search_knowledge"}


def test_gemini_embeddings_use_batch_api_and_retrieval_task(monkeypatch):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"embeddings": [{"values": [0.25, 0.75]}]}

    class Client:
        request = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def post(self, url, **kwargs):
            self.request = (url, kwargs)
            return Response()

    client = Client()
    monkeypatch.setattr(knowledge, "EMBED_STYLE", "gemini")
    monkeypatch.setattr(knowledge, "EMBED_API_KEY", "test-key")
    monkeypatch.setattr(knowledge, "EMBED_MODEL", "gemini-embedding-001")
    monkeypatch.setattr(
        knowledge, "EMBED_URL",
        "https://generativelanguage.googleapis.com/v1beta/models/"
        "gemini-embedding-001:batchEmbedContents",
    )
    monkeypatch.setattr(knowledge.httpx, "AsyncClient", lambda **_kwargs: client)

    import asyncio

    vectors = asyncio.run(
        knowledge.embed(["policy text"], task_type="RETRIEVAL_DOCUMENT")
    )
    url, request = client.request
    assert url.endswith(":batchEmbedContents")
    assert request["headers"] == {"x-goog-api-key": "test-key"}
    assert request["json"]["requests"][0] == {
        "model": "models/gemini-embedding-001",
        "content": {"parts": [{"text": "policy text"}]},
        "taskType": "RETRIEVAL_DOCUMENT",
    }
    assert vectors == [[0.25, 0.75]]
