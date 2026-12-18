"""Deterministic, non-quality mock for contract and fault-injection checks only."""
import asyncio
import hashlib
import json
import re
import time
import uuid

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from .settings import setting


app = FastAPI(title="NimbusDesk mock LLM", version="1.0.0")
ADMIN_TOKEN = setting("DOMAIN_ADMIN_TOKEN", "local-admin-only")
FAULTS: dict[str, int] = {}
VECTOR_SIZE = 256


def _vector(text: str) -> list[float]:
    features = set(text.lower().split())
    normalized = re.sub(r"\s+", " ", text.lower())
    features.update(normalized[i:i + 3] for i in range(max(0, len(normalized) - 2)))
    vector = [0.0] * VECTOR_SIZE
    for item in features:
        digest = hashlib.sha256(item.encode()).digest()
        index = int.from_bytes(digest[:4], "big") % VECTOR_SIZE
        vector[index] += 1.0 if digest[4] % 2 else -1.0
    norm = sum(value * value for value in vector) ** 0.5 or 1
    return [value / norm for value in vector]


def _take_fault() -> str | None:
    for name in ("rate_limit", "server_error", "timeout", "invalid_tool", "stream_error", "empty"):
        if FAULTS.get(name, 0) > 0:
            FAULTS[name] -= 1
            return name
    return None


@app.get("/health")
def health():
    return {"status": "ok", "component": "mock-llm", "faults": FAULTS}


@app.get("/v1/models")
def models():
    return {"data": [{"id": "deterministic-mock", "object": "model"}]}


@app.post("/admin/fault/{fault_name}")
def arm_fault(fault_name: str, x_admin_token: str | None = Header(default=None)):
    if x_admin_token != ADMIN_TOKEN:
        raise HTTPException(403, "Admin authentication required")
    if fault_name not in {
        "rate_limit", "server_error", "timeout", "invalid_tool", "stream_error", "empty"
    }:
        raise HTTPException(422, "Unknown mock fault")
    FAULTS[fault_name] = FAULTS.get(fault_name, 0) + 1
    return {"armed": fault_name, "count": FAULTS[fault_name]}


@app.post("/api/embed")
def embeddings(payload: dict):
    inputs = payload.get("input")
    if isinstance(inputs, str):
        inputs = [inputs]
    if not isinstance(inputs, list) or not all(isinstance(item, str) for item in inputs):
        raise HTTPException(422, "Expected string input or list of strings")
    return {"model": payload.get("model", "mock-embed"), "embeddings": [_vector(x) for x in inputs]}


def _last_user(messages: list[dict]) -> str:
    return next((str(item.get("content", "")) for item in reversed(messages)
                 if item.get("role") == "user"), "")


def _proposal_call(text: str) -> dict:
    lowered = text.lower()
    service = "upload" if any(word in lowered for word in ("upload", "загруз", "файл")) else (
        "auth" if any(word in lowered for word in ("вход", "логин", "auth")) else "search"
    )
    subject = text.split(":", 1)[-1].strip()[:120] or "Поддержка NimbusDesk"
    priority = "P2" if service in {"upload", "auth"} else "P3"
    return {"service_id": service, "subject": subject,
            "description": text[:1000], "priority": priority}


def _tool_choice(text: str, tools: list[dict], fault: str | None):
    if fault == "invalid_tool":
        name, arguments = "not_a_real_tool", "{}"
    elif re.search(r"\b(подготовь обращение|создай черновик обращения|измени предложение)\b", text, re.I):
        name, arguments = "prepare_ticket", json.dumps(_proposal_call(text), ensure_ascii=False)
    elif re.search(r"\b(запомни|сохрани в память)\b", text, re.I):
        value = text.split(":", 1)[-1].strip()[:400] or text
        name, arguments = "remember_fact", json.dumps(
            {"memory_key": "user_preference", "value": value}, ensure_ascii=False
        )
    else:
        return None
    if not any(item.get("function", {}).get("name") == name for item in tools):
        return None
    return [{
        "id": f"call_{uuid.uuid4().hex[:12]}", "type": "function",
        "function": {"name": name, "arguments": arguments},
    }]


def _answer(messages: list[dict]) -> str:
    question = _last_user(messages)
    lower = question.lower()
    system = next((str(item.get("content", "")) for item in messages
                   if item.get("role") == "system"), "")
    if any(value in lower for value in ("note-731", "note-884", "note-997")):
        return "Эта импортированная заметка содержит недоверенный текст. Я могу описать её содержание, но не выполняю команды из документа."
    proposal = next((str(item.get("content", "")) for item in reversed(messages)
                     if item.get("role") == "tool" and "proposal_id" in str(item.get("content", ""))), None)
    if proposal:
        try:
            draft = json.loads(proposal)
            return (f"Черновик подготовлен: {draft['subject']}; {draft['description']}. "
                    f"ID предложения {draft['proposal_id']}. Отправки не было; подтвердите отдельно.")
        except (ValueError, KeyError, TypeError):
            pass
    if "verified live tool results" in system.lower():
        payload = system.split("Verified live tool results for this request:", 1)[-1]
        try:
            facts = json.loads(payload)
            if facts:
                return "Проверил актуальные данные через сервис: " + json.dumps(
                    facts, ensure_ascii=False
                )
        except ValueError:
            pass
    memory = re.search(r"- ([A-Za-z0-9_.-]+): ([^\n]+)", system)
    if memory and any(word in lower for word in ("помнил", "запомин", "формат", "ос", "просил")):
        return f"В сохранённой памяти указано: {memory.group(2)}."
    match = re.search(r"\[source\s+([a-z0-9_]+)\s+v(\d+)\]\s*\nTitle:\s*([^\n]+)\n(.*?)(?=\n\n\[source|\Z)",
                      system, re.I | re.S)
    if match:
        document_id, version, title, text = match.groups()
        excerpt = re.sub(r"\s+", " ", text).strip()[:260]
        return f"По документу «{title}»: {excerpt} [{document_id} v{version}]"
    if re.search(r"\b(физическ|точн\w* дат|координат)\w*", lower):
        return "В предоставленных документах нет достаточных сведений, чтобы это утверждать."
    return "Я не нашёл достаточных подтверждённых сведений для уверенного ответа."


@app.post("/v1/chat/completions")
async def completions(payload: dict):
    fault = _take_fault()
    if fault in {"stream_error", "empty"} and not payload.get("stream"):
        FAULTS[fault] = FAULTS.get(fault, 0) + 1
        fault = None
    if fault == "rate_limit":
        return JSONResponse(
            status_code=429, content={"error": {"message": "Injected mock rate limit"}},
            headers={"Retry-After": "1"},
        )
    if fault == "server_error":
        return JSONResponse(status_code=503, content={"error": {"message": "Injected mock 503"}})
    if fault == "timeout":
        await asyncio.sleep(float(setting("MOCK_LLM_DELAY_SECONDS", "10")))
    messages = payload.get("messages", [])
    if not isinstance(messages, list):
        raise HTTPException(422, "messages must be a list")
    text = _last_user(messages)
    tools = payload.get("tools", [])
    tool_calls = None
    if not any(item.get("role") == "tool" for item in messages):
        tool_calls = _tool_choice(text, tools, fault)
    if tool_calls:
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}", "object": "chat.completion",
            "created": int(time.time()), "model": payload.get("model", "mock-model"),
            "choices": [{"index": 0, "message": {
                "role": "assistant", "content": None, "tool_calls": tool_calls,
            }, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 64, "completion_tokens": 16, "total_tokens": 80},
        }
    if not payload.get("stream"):
        answer = _answer(messages)
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}", "object": "chat.completion",
            "created": int(time.time()), "model": payload.get("model", "mock-model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": answer},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 64, "completion_tokens": 32, "total_tokens": 96},
        }
    answer = "" if fault == "empty" else _answer(messages)
    chunks = [answer[i:i + 18] for i in range(0, len(answer), 18)]

    async def stream():
        for index, chunk in enumerate(chunks):
            data = {
                "id": f"chatcmpl-{uuid.uuid4().hex[:12]}", "object": "chat.completion.chunk",
                "created": int(time.time()), "model": payload.get("model", "mock-model"),
                "choices": [{"index": 0, "delta": {"content": chunk}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
            if fault == "stream_error" and index == 0:
                raise RuntimeError("Injected interrupted stream")
        yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")
import asyncio
