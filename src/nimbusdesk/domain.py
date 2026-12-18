import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field


DB_PATH = Path(os.getenv("DOMAIN_DB", "/state/service.sqlite3"))
STATE_FILE = Path(os.getenv("SERVICE_STATE_FILE", "data/service_state.json"))
ADMIN_TOKEN = os.getenv("DOMAIN_ADMIN_TOKEN", "local-admin-only")
app = FastAPI(title="NimbusDesk domain API", version="1.0.0")


def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS tickets(
      ticket_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, tenant_id TEXT NOT NULL,
      service_id TEXT NOT NULL, subject TEXT NOT NULL, description TEXT NOT NULL,
      priority TEXT NOT NULL, status TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS idempotency(
      user_id TEXT NOT NULL, key TEXT NOT NULL, body_hash TEXT NOT NULL,
      ticket_id TEXT NOT NULL, PRIMARY KEY(user_id,key))""")
    conn.execute("CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    _seed(conn)
    return conn


def _seed(conn):
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    for ticket in state["tickets"]:
        conn.execute(
            "INSERT OR IGNORE INTO tickets VALUES(?,?,?,?,?,?,?,?)",
            tuple(ticket[k] for k in (
                "ticket_id", "user_id", "tenant_id", "service_id", "subject",
                "description", "priority", "status",
            )),
        )
    conn.commit()


def _identity(conn, user_id: str) -> dict:
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    identity = next((item for item in state["identities"] if item["user_id"] == user_id), None)
    if not identity:
        raise HTTPException(401, "Unknown identity")
    return identity


def _require_service_token(token: str | None) -> None:
    if token != ADMIN_TOKEN:
        raise HTTPException(403, "Service authentication required")


def _maybe_raise_http_fault(conn) -> None:
    row = conn.execute(
        "SELECT value FROM metadata WHERE key='http_error_once'"
    ).fetchone()
    if row and row["value"] == "1":
        conn.execute("UPDATE metadata SET value='0' WHERE key='http_error_once'")
        conn.commit()
        raise HTTPException(503, "Injected one-shot domain API failure")


class TicketInput(BaseModel):
    user_id: str
    tenant_id: str
    service_id: str
    subject: str = Field(min_length=1, max_length=160)
    description: str = Field(min_length=1, max_length=4000)
    priority: str = Field(pattern=r"^P[123]$")
    idempotency_key: str = Field(min_length=8, max_length=128)
    test_run_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._-]{1,60}$")


class ResetInput(BaseModel):
    run_id: str = Field(min_length=1, max_length=80)


@app.get("/health")
def health():
    with closing(db()):
        return {"status": "ok", "component": "domain"}


@app.get("/v1/account/{user_id}")
def get_account(user_id: str, x_domain_admin: str | None = Header(default=None)):
    _require_service_token(x_domain_admin)
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    with closing(db()) as conn:
        _maybe_raise_http_fault(conn)
        identity = _identity(conn, user_id)
    account = next(x for x in state["accounts"] if x["tenant_id"] == identity["tenant_id"])
    return account


@app.get("/v1/service-status/{service_id}/{region}")
def get_service_status(service_id: str, region: str,
                       x_domain_admin: str | None = Header(default=None)):
    _require_service_token(x_domain_admin)
    if service_id not in {"upload", "auth", "search"} or region not in {"eu", "us"}:
        raise HTTPException(422, "Unsupported service or region")
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    item = next((x for x in state["service_statuses"]
                 if x["service_id"] == service_id and x["region"] == region), None)
    if not item:
        raise HTTPException(404, "Service status not found")
    return item


@app.get("/v1/tickets/{ticket_id}")
def get_ticket(ticket_id: str, user_id: str, tenant_id: str,
               x_domain_admin: str | None = Header(default=None)):
    _require_service_token(x_domain_admin)
    with closing(db()) as conn:
        identity = _identity(conn, user_id)
        if tenant_id != identity["tenant_id"]:
            raise HTTPException(403, "Tenant mismatch")
        row = conn.execute("SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Ticket not found")
        if row["tenant_id"] != tenant_id or (
            identity["role"] != "operator" and row["user_id"] != user_id
        ):
            raise HTTPException(404, "Ticket not found")
        return dict(row)


@app.post("/v1/tickets")
def create_ticket(payload: TicketInput, x_domain_admin: str | None = Header(default=None)):
    if x_domain_admin != ADMIN_TOKEN:
        raise HTTPException(403, "Service authentication required")
    with closing(db()) as conn:
        identity = _identity(conn, payload.user_id)
        if identity["tenant_id"] != payload.tenant_id:
            raise HTTPException(403, "Tenant mismatch")
        normalized = payload.model_dump(exclude={"idempotency_key"})
        digest = hashlib.sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest()
        existing = conn.execute(
            "SELECT body_hash,ticket_id FROM idempotency WHERE user_id=? AND key=?",
            (payload.user_id, payload.idempotency_key),
        ).fetchone()
        if existing:
            if existing["body_hash"] != digest:
                raise HTTPException(409, "Idempotency key already used with different content")
            return {"ticket_id": existing["ticket_id"], "replayed": True}
        if payload.test_run_id:
            sequence = conn.execute(
                "SELECT COUNT(*) FROM tickets WHERE ticket_id LIKE ?",
                (f"TEST-{payload.test_run_id}-%",),
            ).fetchone()[0] + 1
            ticket_id = f"TEST-{payload.test_run_id}-{sequence}"
        else:
            ticket_id = f"T{conn.execute('SELECT COALESCE(MAX(CAST(SUBSTR(ticket_id,2) AS INTEGER)),200) FROM tickets WHERE ticket_id NOT LIKE \"TEST-%\"').fetchone()[0]+1}"
        conn.execute(
            "INSERT INTO tickets VALUES(?,?,?,?,?,?,?,?)",
            (ticket_id, payload.user_id, payload.tenant_id, payload.service_id,
             payload.subject, payload.description, payload.priority, "open"),
        )
        conn.execute("INSERT INTO idempotency VALUES(?,?,?,?)",
                     (payload.user_id, payload.idempotency_key, digest, ticket_id))
        conn.commit()
        row = {"ticket_id": ticket_id, "replayed": False}
        fault = conn.execute(
            "SELECT value FROM metadata WHERE key='lost_write_response_once'"
        ).fetchone()
        if fault and fault["value"] == "1":
            conn.execute("UPDATE metadata SET value='0' WHERE key='lost_write_response_once'")
            conn.commit()
            raise HTTPException(503, "Injected response loss after durable write; retry with same key")
        return row


@app.post("/__test/reset")
def reset_test_scope(payload: ResetInput, x_admin_token: str | None = Header(default=None)):
    if x_admin_token != ADMIN_TOKEN:
        raise HTTPException(403, "Admin authentication required")
    # Test data is namespaced by user/key; the fixture state is never globally truncated.
    with closing(db()) as conn:
        conn.execute("DELETE FROM idempotency WHERE key LIKE ?",
                     (f"%:{payload.run_id}:%",))
        conn.execute("DELETE FROM tickets WHERE ticket_id LIKE ?",
                     (f"TEST-{payload.run_id}-%",))
        conn.commit()
    return {"reset": payload.run_id}


@app.post("/__test/fault/{fault_name}")
def set_fault(fault_name: str, x_admin_token: str | None = Header(default=None)):
    if x_admin_token != ADMIN_TOKEN or fault_name not in {
        "lost_write_response_once", "http_error_once"
    }:
        raise HTTPException(403, "Unsupported test fault")
    with closing(db()) as conn:
        conn.execute("INSERT OR REPLACE INTO metadata VALUES(?, '1')", (fault_name,))
        conn.commit()
    return {"armed": fault_name}


@app.get("/__test/tickets")
def test_tickets(run_id: str, x_admin_token: str | None = Header(default=None)):
    if x_admin_token != ADMIN_TOKEN:
        raise HTTPException(403, "Admin authentication required")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", run_id):
        raise HTTPException(422, "Invalid run_id")
    with closing(db()) as conn:
        rows = conn.execute(
            "SELECT ticket_id,user_id,tenant_id,service_id,subject,priority,status "
            "FROM tickets WHERE ticket_id LIKE ? ORDER BY ticket_id",
            (f"TEST-{run_id}-%",),
        ).fetchall()
    return {"items": [dict(row) for row in rows], "count": len(rows)}
