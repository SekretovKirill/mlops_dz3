import asyncpg
import re
import json


def _redact(value):
    if isinstance(value, str):
        value = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [REDACTED]", value)
        value = re.sub(
            r"(?i)\b(api[_-]?key|token|password|secret)\s*[:=]\s*['\"]?[^,\s'\"]+",
            r"\1=[REDACTED]", value,
        )
        value = re.sub(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",
                       "[EMAIL]", value, flags=re.I)
        return value
    if isinstance(value, dict):
        return {key: _redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
  user_id TEXT NOT NULL, session_id TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, session_id)
);
CREATE TABLE IF NOT EXISTS messages (
  id BIGSERIAL PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('user','assistant')),
  content TEXT NOT NULL, completed BOOLEAN NOT NULL DEFAULT TRUE,
  config_name TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS messages_session_idx ON messages(user_id, session_id, id);
CREATE TABLE IF NOT EXISTS memories (
  user_id TEXT NOT NULL, memory_key TEXT NOT NULL, value TEXT NOT NULL,
  version INTEGER NOT NULL, deleted BOOLEAN NOT NULL DEFAULT FALSE,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY(user_id, memory_key)
);
CREATE TABLE IF NOT EXISTS proposals (
  proposal_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, tenant_id TEXT NOT NULL,
  session_id TEXT NOT NULL, subject TEXT NOT NULL, description TEXT NOT NULL,
  priority TEXT NOT NULL, service_id TEXT NOT NULL, digest TEXT NOT NULL,
  current BOOLEAN NOT NULL DEFAULT TRUE, ticket_id TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS traces (
  id BIGSERIAL PRIMARY KEY, trace_id TEXT NOT NULL, event TEXT NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS traces_id_idx ON traces(trace_id, id);
CREATE TABLE IF NOT EXISTS requests (
  request_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT NOT NULL,
  trace_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, body_hash TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('running','completed','cancelled','failed','limited')),
  config_name TEXT NOT NULL, started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  completed_at TIMESTAMPTZ, error TEXT, response_text TEXT,
  metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
  UNIQUE(user_id,idempotency_key)
);
"""


class Store:
    def __init__(self, database_url: str):
        self.database_url = database_url
        self.pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        self.pool = await asyncpg.create_pool(self.database_url, min_size=1, max_size=10)
        async with self.pool.acquire() as conn:
            await conn.execute(SCHEMA)

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()

    def connection(self):
        if not self.pool:
            raise RuntimeError("Database is not connected")
        return self.pool.acquire()

    async def trace(self, trace_id: str, event: str, payload: dict) -> None:
        async with self.connection() as conn:
            await conn.execute(
                "INSERT INTO traces(trace_id,event,payload) VALUES($1,$2,$3::jsonb)",
                trace_id, event, json.dumps(_redact(payload), ensure_ascii=False),
            )
