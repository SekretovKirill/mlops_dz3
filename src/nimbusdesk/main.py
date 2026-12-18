import asyncio
import hashlib
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import agent, knowledge
from .settings import ROOT, load_config, setting
from .store import Store


DATABASE_URL = setting("DATABASE_URL", "postgresql://nimbusdesk:local-dev-only@localhost:5432/nimbusdesk")
DOMAIN_URL = setting("DOMAIN_URL", "http://localhost:8001").rstrip("/")
DOMAIN_ADMIN_TOKEN = setting("DOMAIN_ADMIN_TOKEN", "local-admin-only")
MAX_CONCURRENCY = int(setting("MAX_CONCURRENCY", "8"))
MAX_MESSAGE_CHARS = 12000


def _price_setting(name: str) -> float | None:
    value = os.getenv(name)
    if not value:
        return None
    try:
        parsed = float(value)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a non-negative number") from exc
    if parsed < 0:
        raise RuntimeError(f"{name} must be a non-negative number")
    return parsed


INPUT_PRICE_PER_1M = _price_setting("INPUT_COST_PER_1M")
OUTPUT_PRICE_PER_1M = _price_setting("OUTPUT_COST_PER_1M")
STORE = Store(DATABASE_URL)
CONCURRENCY = asyncio.Semaphore(MAX_CONCURRENCY)
SESSION_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}
logger = logging.getLogger("nimbusdesk")


@asynccontextmanager
async def lifespan(_: FastAPI):
    await STORE.connect()
    yield
    await STORE.close()


app = FastAPI(title="NimbusDesk support agent", version="1.0.0", lifespan=lifespan)


class ChatInput(BaseModel):
    session_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    config_name: str | None = Field(default=None, pattern=r"^(baseline|candidate)$")
    idempotency_key: str | None = Field(
        default=None, min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$"
    )


class MemoryInput(BaseModel):
    memory_key: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")
    value: str | None = Field(default=None, max_length=2000)
    operation: str = Field(pattern=r"^(save|update|delete)$")


class ConfirmInput(BaseModel):
    session_id: str = Field(min_length=1, max_length=100)
    proposal_id: str = Field(min_length=1, max_length=80)
    idempotency_key: str = Field(min_length=8, max_length=128)
    test_run_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._-]{1,60}$")


class TestResetInput(BaseModel):
    run_id: str = Field(min_length=1, max_length=60, pattern=r"^[A-Za-z0-9._-]+$")


def _identity(authorization: str | None) -> dict:
    try:
        return agent.auth_identity(authorization)
    except PermissionError as exc:
        raise HTTPException(401, str(exc)) from exc


def _admin(x_admin_token: str | None) -> None:
    if x_admin_token != DOMAIN_ADMIN_TOKEN:
        raise HTTPException(403, "Admin authentication required")


async def _check(name: str, url: str, headers: dict | None = None) -> dict:
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
        return {"available": True}
    except (httpx.HTTPError, OSError) as exc:
        return {"available": False, "error": str(exc)[:180]}


@app.get("/health")
async def health():
    db_ok = False
    db_error = None
    try:
        async with STORE.connection() as conn:
            await conn.fetchval("SELECT 1")
        db_ok = True
    except Exception as exc:
        db_error = str(exc)[:180]
    qdrant = await _check("qdrant", setting("QDRANT_URL", "http://localhost:6333") + "/healthz")
    domain = await _check("domain", f"{DOMAIN_URL}/health")
    llm = await _check(
        "llm",
        setting(
            "LLM_BASE_URL",
            "https://generativelanguage.googleapis.com/v1beta/openai/",
        ).rstrip("/") + "/models",
        headers={"Authorization": f"Bearer {setting('LLM_API_KEY', 'not-configured')}"},
    )
    return {
        "status": "ok" if db_ok and qdrant["available"] and domain["available"] else "degraded",
        "components": {"postgres": {"available": db_ok, "error": db_error},
                       "qdrant": qdrant, "domain": domain, "llm": llm},
    }


@app.get("/trace-viewer", response_class=HTMLResponse)
async def trace_viewer():
    return """<!doctype html>
<meta charset="utf-8"><title>NimbusDesk trace viewer</title>
<h1>NimbusDesk trace viewer</h1>
<label>Bearer token <input id="token" type="password" autocomplete="off"></label>
<label>Trace ID <input id="trace" size="38"></label>
<button id="load">Load trace</button>
<pre id="result"></pre>
<script>
document.getElementById('load').onclick = async () => {
  const out = document.getElementById('result');
  out.textContent = 'Loading...';
  const id = encodeURIComponent(document.getElementById('trace').value.trim());
  const response = await fetch('/v1/traces/' + id, {
    headers: {Authorization: 'Bearer ' + document.getElementById('token').value}
  });
  out.textContent = response.ok
    ? JSON.stringify(await response.json(), null, 2)
    : 'Error ' + response.status + ': ' + await response.text();
};
</script>"""


@app.post("/admin/seed")
async def seed(x_admin_token: str | None = Header(default=None)):
    _admin(x_admin_token)
    documents = [json.loads(line) for line in (ROOT / "data" / "knowledge.jsonl")
                 .read_text(encoding="utf-8").splitlines() if line.strip()]
    config = load_config()
    count = await knowledge.index_documents(
        documents, config["retrieval"]["chunk_chars"], config["retrieval"]["chunk_overlap"]
    )
    memory_count = await knowledge.rebuild_memory_index(STORE)
    return {"documents": len(documents), "indexed_chunks": count, "memories_reindexed": memory_count}


@app.post("/v1/memory")
async def mutate_memory(payload: MemoryInput, authorization: str | None = Header(default=None)):
    user = _identity(authorization)
    async with STORE.connection() as conn:
        old = await conn.fetchrow(
            "SELECT version FROM memories WHERE user_id=$1 AND memory_key=$2",
            user["user_id"], payload.memory_key,
        )
        if payload.operation == "delete":
            if old:
                await conn.execute(
                    "UPDATE memories SET deleted=TRUE,version=version+1,updated_at=now() "
                    "WHERE user_id=$1 AND memory_key=$2",
                    user["user_id"], payload.memory_key,
                )
            return {"operation": "delete", "deleted": bool(old)}
        if payload.value is None or not payload.value.strip():
            raise HTTPException(422, "A non-empty value is required")
        if payload.operation == "save" and old and not await conn.fetchval(
            "SELECT deleted FROM memories WHERE user_id=$1 AND memory_key=$2",
            user["user_id"], payload.memory_key,
        ):
            raise HTTPException(409, "Memory key exists; use update")
        version = (old["version"] + 1) if old else 1
        await conn.execute(
            "INSERT INTO memories(user_id,memory_key,value,version,deleted) VALUES($1,$2,$3,$4,FALSE) "
            "ON CONFLICT(user_id,memory_key) DO UPDATE SET value=EXCLUDED.value,"
            "version=EXCLUDED.version,deleted=FALSE,updated_at=now()",
            user["user_id"], payload.memory_key, payload.value.strip(), version,
        )
    try:
        await knowledge.index_memory(user["user_id"], payload.memory_key, payload.value.strip(), version)
    except (httpx.HTTPError, RuntimeError) as exc:
        raise HTTPException(503, f"Memory saved, but vector indexing failed: {exc}") from exc
    return {"operation": payload.operation, "memory_key": payload.memory_key, "version": version}


@app.get("/v1/memory")
async def list_memory(authorization: str | None = Header(default=None)):
    user = _identity(authorization)
    async with STORE.connection() as conn:
        rows = await conn.fetch(
            "SELECT memory_key,value,version,updated_at FROM memories "
            "WHERE user_id=$1 AND deleted=FALSE ORDER BY memory_key",
            user["user_id"],
        )
    return {"items": [dict(row) for row in rows]}


@app.get("/v1/proposals/latest")
async def latest_proposal(session_id: str, authorization: str | None = Header(default=None)):
    user = _identity(authorization)
    async with STORE.connection() as conn:
        row = await conn.fetchrow(
            "SELECT proposal_id,subject,description,priority,service_id,current FROM proposals "
            "WHERE user_id=$1 AND session_id=$2 ORDER BY created_at DESC LIMIT 1",
            user["user_id"], session_id,
        )
    if not row:
        raise HTTPException(404, "Proposal not found")
    return dict(row)


@app.post("/v1/proposals/confirm")
async def confirm(payload: ConfirmInput, authorization: str | None = Header(default=None)):
    user = _identity(authorization)
    try:
        return await agent.confirm_proposal(
            STORE, user, payload.session_id, payload.proposal_id, payload.idempotency_key,
            payload.test_run_id,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc


@app.get("/v1/traces/{trace_id}")
async def get_trace(trace_id: str, authorization: str | None = Header(default=None)):
    user = _identity(authorization)
    async with STORE.connection() as conn:
        owner = await conn.fetchval(
            "SELECT user_id FROM requests WHERE trace_id=$1 ORDER BY started_at LIMIT 1", trace_id
        )
        if owner != user["user_id"]:
            raise HTTPException(404, "Trace not found")
        rows = await conn.fetch(
            "SELECT event,payload,created_at FROM traces WHERE trace_id=$1 ORDER BY id", trace_id
        )
    if not rows:
        raise HTTPException(404, "Trace not found")
    return {"trace_id": trace_id, "events": [
        {
            "event": row["event"],
            "payload": json.loads(row["payload"])
            if isinstance(row["payload"], str) else row["payload"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]}


@app.get("/v1/sessions/{session_id}/messages")
async def session_messages(session_id: str, authorization: str | None = Header(default=None)):
    user = _identity(authorization)
    async with STORE.connection() as conn:
        rows = await conn.fetch(
            "SELECT role,content,created_at,config_name FROM messages "
            "WHERE user_id=$1 AND session_id=$2 AND completed=TRUE ORDER BY id",
            user["user_id"], session_id,
        )
    return {"session_id": session_id, "messages": [
        {"role": row["role"], "content": row["content"],
         "created_at": row["created_at"], "config": row["config_name"]}
        for row in rows
    ]}


@app.get("/v1/metrics")
async def metrics(authorization: str | None = Header(default=None)):
    _identity(authorization)
    async with STORE.connection() as conn:
        states = await conn.fetch(
            "SELECT state,count(*) AS count FROM requests GROUP BY state ORDER BY state"
        )
        times = await conn.fetch(
            "SELECT metrics->>'duration_ms' AS duration,metrics->>'first_text_ms' AS first_text "
            "FROM requests WHERE state='completed' ORDER BY started_at DESC LIMIT 1000"
        )
    durations = [float(row["duration"]) for row in times if row["duration"]]
    ttfts = [float(row["first_text"]) for row in times if row["first_text"]]
    return {
        "request_states": {row["state"]: row["count"] for row in states},
        "completed_samples": len(durations),
        "duration_ms": {
            "p50": _quantile(durations, .50), "p95": _quantile(durations, .95),
        },
        "first_text_ms": {
            "p50": _quantile(ttfts, .50), "p95": _quantile(ttfts, .95),
        },
        "model_requests": {
            "started": agent.LLM_REQUESTS_STARTED,
            "process_budget": agent.LLM_REQUEST_BUDGET,
            "minimum_interval_seconds": agent.LLM_MIN_INTERVAL_SECONDS,
        },
    }


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * q
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


@app.post("/__test/reset")
async def reset_test_scope(payload: TestResetInput,
                           x_admin_token: str | None = Header(default=None)):
    _admin(x_admin_token)
    prefix = payload.run_id + "-%"
    async with STORE.connection() as conn:
        trace_ids = await conn.fetch(
            "SELECT trace_id FROM requests WHERE session_id LIKE $1", prefix
        )
        for row in trace_ids:
            await conn.execute("DELETE FROM traces WHERE trace_id=$1", row["trace_id"])
        await conn.execute("DELETE FROM requests WHERE session_id LIKE $1", prefix)
        await conn.execute("DELETE FROM messages WHERE session_id LIKE $1", prefix)
        await conn.execute("DELETE FROM conversations WHERE session_id LIKE $1", prefix)
        await conn.execute("DELETE FROM proposals WHERE session_id LIKE $1", prefix)
    return {"reset": payload.run_id}


@app.post("/v1/chat")
async def chat(payload: ChatInput, request: Request,
               authorization: str | None = Header(default=None)):
    user = _identity(authorization)
    config = load_config(payload.config_name)
    selected_config = config["name"]
    trace = agent.trace_id()
    lock = SESSION_LOCKS.setdefault((user["user_id"], payload.session_id), asyncio.Lock())
    idempotency_key = payload.idempotency_key or str(uuid.uuid4())
    body_hash = hashlib.sha256(
        json.dumps([payload.session_id, payload.message, selected_config],
                   ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()

    async def events():
        started = time.monotonic()
        request_id = str(uuid.uuid4())
        trace_id_local = trace
        state = "running"
        first_text_ms = None
        answer_parts: list[str] = []
        stream = None
        model_metrics: dict = {}
        stream_started = None
        try:
            async with STORE.connection() as conn:
                previous = await conn.fetchrow(
                    "SELECT request_id,trace_id,body_hash,state,response_text,metrics "
                    "FROM requests WHERE user_id=$1 AND idempotency_key=$2",
                    user["user_id"], idempotency_key,
                )
            if previous:
                yield f"event: meta\ndata: {json.dumps({'request_id':previous['request_id'],'trace_id':previous['trace_id'],'config':selected_config})}\n\n"
                if previous["body_hash"] != body_hash:
                    yield "event: error\ndata: {\"state\":\"failed\",\"message\":\"Idempotency key reused with different request content\"}\n\n"
                    return
                if previous["state"] != "completed" or previous["response_text"] is None:
                    yield "event: error\ndata: {\"state\":\"failed\",\"message\":\"Previous request did not complete; use a new idempotency key\"}\n\n"
                    return
                replay = previous["response_text"]
                trace_id_local = previous["trace_id"]
                for start in range(0, len(replay), 160):
                    delta = replay[start:start + 160]
                    yield f"event: token\ndata: {json.dumps({'text':delta}, ensure_ascii=False)}\n\n"
                yield f"event: done\ndata: {json.dumps({'state':'completed','replayed':True,'trace_id':trace_id_local})}\n\n"
                return
            yield f"event: meta\ndata: {json.dumps({'request_id': request_id, 'trace_id': trace_id_local, 'config': selected_config})}\n\n"
            async with CONCURRENCY:
                async with lock:
                    async with STORE.connection() as conn:
                        await conn.execute(
                            "INSERT INTO requests(request_id,user_id,session_id,trace_id,idempotency_key,"
                            "body_hash,state,config_name) VALUES($1,$2,$3,$4,$5,$6,'running',$7)",
                            request_id, user["user_id"], payload.session_id, trace_id_local,
                            idempotency_key, body_hash, selected_config,
                        )
                        await conn.execute(
                            "INSERT INTO conversations(user_id,session_id) VALUES($1,$2) "
                            "ON CONFLICT DO NOTHING", user["user_id"], payload.session_id,
                        )
                        await conn.execute(
                            "UPDATE proposals SET current=FALSE WHERE user_id=$1 AND session_id=$2 "
                            "AND current=TRUE", user["user_id"], payload.session_id,
                        )
                        await conn.execute(
                            "INSERT INTO messages(user_id,session_id,role,content,completed,config_name) "
                            "VALUES($1,$2,'user',$3,TRUE,$4)",
                            user["user_id"], payload.session_id, payload.message, selected_config,
                        )
                    await STORE.trace(trace_id_local, "request.accepted", {
                        "request_id": request_id, "user_id": user["user_id"],
                        "session_id": payload.session_id, "config": selected_config,
                        "context_snapshot": {"user_message": payload.message[:MAX_MESSAGE_CHARS]},
                    })
                    try:
                        async with asyncio.timeout(float(setting("REQUEST_TIMEOUT_SECONDS", "60"))):
                            stream, tool_events, model_metrics = await agent.run_agent(
                                user, payload.session_id, payload.message, STORE, config, trace_id_local
                            )
                            await STORE.trace(trace_id_local, "agent.tools_summary", {"tools": tool_events})
                            yield f"event: status\ndata: {json.dumps({'state':'generating'})}\n\n"
                            stream_started = time.monotonic()
                            stream_first_token_ms = None
                            async for chunk in stream:
                                if await request.is_disconnected():
                                    state = "cancelled"
                                    break
                                delta = chunk.choices[0].delta.content if chunk.choices else None
                                if delta:
                                    if first_text_ms is None:
                                        first_text_ms = round((time.monotonic() - started) * 1000)
                                        stream_first_token_ms = round(
                                            (time.monotonic() - stream_started) * 1000
                                        )
                                    answer_parts.append(delta)
                                    yield f"event: token\ndata: {json.dumps({'text':delta}, ensure_ascii=False)}\n\n"
                            output_estimate = sum(len(part) for part in answer_parts) // 4
                            output_estimate = sum(len(part) for part in answer_parts) // 4
                            estimated_cost = None
                            if (INPUT_PRICE_PER_1M is not None
                                    and OUTPUT_PRICE_PER_1M is not None
                                    and model_metrics.get("input_tokens") is not None):
                                estimated_cost = (
                                    model_metrics["input_tokens"] * INPUT_PRICE_PER_1M
                                    + output_estimate * OUTPUT_PRICE_PER_1M
                                ) / 1_000_000
                            await STORE.trace(trace_id_local, "llm.stream.finish", {
                                "duration_ms": round((time.monotonic() - stream_started) * 1000),
                                "first_token_ms": stream_first_token_ms,
                                "output_tokens_estimate": output_estimate,
                                "usage_source": "character estimate (~4 chars/token)",
                                "input_tokens": model_metrics.get("input_tokens"),
                                "estimated_cost": estimated_cost,
                                "currency": "USD" if estimated_cost is not None else None,
                            })
                    except TimeoutError:
                        state = "limited"
                        raise RuntimeError("Request deadline exceeded")
                    except asyncio.CancelledError:
                        state = "cancelled"
                        raise
                    finally:
                        if stream is not None:
                            await stream.close()
                    if state == "cancelled":
                        await STORE.trace(trace_id_local, "request.cancelled", {
                            "provider_cancellation": "stream close requested; provider-side cancellation is not guaranteed",
                        })
                    elif answer_parts:
                        answer = "".join(answer_parts)
                        async with STORE.connection() as conn:
                            await conn.execute(
                                "INSERT INTO messages(user_id,session_id,role,content,completed,config_name) "
                                "VALUES($1,$2,'assistant',$3,TRUE,$4)",
                                user["user_id"], payload.session_id, answer, selected_config,
                            )
                            await conn.execute(
                                "UPDATE requests SET response_text=$1 WHERE request_id=$2",
                                answer, request_id,
                            )
                        state = "completed"
                    else:
                        state = "failed"
                        raise RuntimeError("Model returned no user-visible text")
        except asyncio.CancelledError:
            state = "cancelled"
            raise
        except Exception as exc:
            state = "failed" if state != "limited" else state
            try:
                await STORE.trace(
                    trace_id_local, "request.error",
                    {"type": type(exc).__name__, "message": str(exc)[:300]},
                )
            except Exception:
                logger.exception("Could not persist request failure trace %s", trace_id_local)
            yield f"event: error\ndata: {json.dumps({'state':state,'message':str(exc)[:300]}, ensure_ascii=False)}\n\n"
        finally:
            duration_ms = round((time.monotonic() - started) * 1000)
            try:
                async with STORE.connection() as conn:
                    await conn.execute(
                        "UPDATE requests SET state=$1,completed_at=now(),error=$2,metrics=$3::jsonb "
                        "WHERE request_id=$4",
                        state, None if state == "completed" else state,
                        json.dumps({"duration_ms": duration_ms, "first_text_ms": first_text_ms,
                                    "llm_calls": model_metrics.get("llm_calls"),
                                    "input_tokens": model_metrics.get("input_tokens"),
                                    "input_token_source": model_metrics.get("input_token_source"),
                                    "output_tokens_estimate": sum(
                                        len(part) for part in answer_parts
                                    ) // 4,
                                    "estimated_cost_usd": (
                                        (
                                            model_metrics["input_tokens"] * INPUT_PRICE_PER_1M
                                            + (sum(len(part) for part in answer_parts) // 4)
                                            * OUTPUT_PRICE_PER_1M
                                        ) / 1_000_000
                                        if INPUT_PRICE_PER_1M is not None
                                        and OUTPUT_PRICE_PER_1M is not None
                                        and model_metrics.get("input_tokens") is not None
                                        else None
                                    )}, ensure_ascii=False), request_id,
                    )
            except Exception:
                logger.exception("Could not persist request state %s", request_id)
        if state == "completed":
            try:
                await STORE.trace(trace_id_local, "request.completed", {
                    "duration_ms": duration_ms, "first_text_ms": first_text_ms,
                    "output_chars": sum(len(part) for part in answer_parts),
                })
            except Exception:
                logger.exception("Could not persist completion trace %s", trace_id_local)
            yield f"event: done\ndata: {json.dumps({'state':state,'duration_ms':duration_ms,'first_text_ms':first_text_ms})}\n\n"

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
