import hashlib
import json
import os
import re
import uuid

import httpx


QDRANT = os.getenv("QDRANT_URL", "http://localhost:6333").rstrip("/")
COLLECTION = os.getenv("QDRANT_COLLECTION", "nimbusdesk_gemini_embedding_001")
MEMORY_COLLECTION = os.getenv(
    "QDRANT_MEMORY_COLLECTION", "nimbusdesk_gemini_memory_embedding_001"
)
EMBED_URL = os.getenv(
    "EMBEDDING_URL",
    "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:batchEmbedContents",
)
EMBED_MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
EMBED_API_KEY = os.getenv("EMBEDDING_API_KEY", "")
EMBED_STYLE = os.getenv("EMBEDDING_API_STYLE", "gemini")
NAMESPACE = uuid.UUID("da91db36-25c0-4c44-82be-06e22890679d")


async def embed(texts: list[str], task_type: str | None = None) -> list[list[float]]:
    if EMBED_STYLE == "gemini":
        if not EMBED_API_KEY:
            raise RuntimeError("EMBEDDING_API_KEY is required for Gemini embeddings")
        headers = {"x-goog-api-key": EMBED_API_KEY}
        body = {"requests": [
            {
                "model": f"models/{EMBED_MODEL}",
                "content": {"parts": [{"text": text}]},
                **({"taskType": task_type} if task_type else {}),
            }
            for text in texts
        ]}
    else:
        headers = {"Authorization": f"Bearer {EMBED_API_KEY}"} if EMBED_API_KEY else {}
        body = {"model": EMBED_MODEL, "input": texts}
    async with httpx.AsyncClient(timeout=45) as client:
        response = await client.post(EMBED_URL, json=body, headers=headers)
        response.raise_for_status()
    data = response.json()
    if EMBED_STYLE == "openai":
        rows = data.get("data")
        vectors = [row["embedding"] for row in sorted(rows, key=lambda row: row["index"])] if rows else None
    elif EMBED_STYLE == "ollama":
        vectors = data.get("embeddings")
    elif EMBED_STYLE == "gemini":
        rows = data.get("embeddings")
        vectors = [row["values"] for row in rows] if rows else None
    else:
        raise ValueError(f"Unknown embedding API style: {EMBED_STYLE}")
    if vectors is None and data.get("embedding") is not None:
        vectors = [data["embedding"]]
    if not isinstance(vectors, list) or len(vectors) != len(texts):
        raise RuntimeError("Embedding provider returned an invalid vector count")
    return vectors


async def _ensure_collection(name: str, vector_size: int) -> None:
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(f"{QDRANT}/collections/{name}")
        if response.status_code == 200:
            return
        if response.status_code != 404:
            response.raise_for_status()
        created = await client.put(
            f"{QDRANT}/collections/{name}",
            json={"vectors": {"size": vector_size, "distance": "Cosine"}},
        )
        created.raise_for_status()


def _chunks(text: str, size: int, overlap: int) -> list[str]:
    words = text.split()
    chunks: list[str] = []
    current: list[str] = []
    length = 0
    for word in words:
        if current and length + len(word) + 1 > size:
            chunks.append(" ".join(current))
            keep: list[str] = []
            kept = 0
            for item in reversed(current):
                if kept + len(item) + 1 > overlap:
                    break
                keep.insert(0, item)
                kept += len(item) + 1
            current, length = keep, kept
        current.append(word)
        length += len(word) + 1
    if current:
        chunks.append(" ".join(current))
    return chunks or [text]


async def index_documents(documents: list[dict], chunk_chars: int = 900,
                          chunk_overlap: int = 100) -> int:
    current_by_id: dict[str, int] = {}
    for doc in documents:
        if doc["status"] == "current":
            current_by_id[doc["document_id"]] = doc["version"]
    # Mark previous versions stale before upserting new chunks; retries remain idempotent.
    async with httpx.AsyncClient(timeout=30) as client:
        exists = await client.get(f"{QDRANT}/collections/{COLLECTION}")
        if exists.status_code == 200:
            for document_id, version in current_by_id.items():
                response = await client.post(
                    f"{QDRANT}/collections/{COLLECTION}/points/payload?wait=true",
                    json={
                        "payload": {"status": "obsolete", "current_version": version},
                        "filter": {
                            "must": [{"key": "document_id", "match": {"value": document_id}}],
                            "must_not": [{"key": "version", "match": {"value": version}}],
                        },
                    },
                )
                response.raise_for_status()
        elif exists.status_code != 404:
            exists.raise_for_status()
    points: list[dict] = []
    texts: list[str] = []
    for doc in documents:
        # Keep obsolete source records for audit, but never make them retrievable.
        for index, chunk in enumerate(_chunks(doc["text"], chunk_chars, chunk_overlap)):
            body = f'{doc["title"]}\n{chunk}'
            point_key = f'{doc["document_id"]}:{doc["version"]}:{index}'
            point_id = str(uuid.uuid5(NAMESPACE, point_key))
            payload = {
                "document_id": doc["document_id"], "version": doc["version"],
                "chunk_id": index, "scope": doc["scope"], "tenant_id": doc["tenant_id"],
                "status": doc["status"], "current_version": current_by_id.get(doc["document_id"]),
                "title": doc["title"], "text": chunk, "source_kind": doc["source_kind"],
                "content_hash": hashlib.sha256(chunk.encode()).hexdigest(),
            }
            points.append({"id": point_id, "payload": payload})
            texts.append(body)
    if not points:
        return 0
    vectors = await embed(texts, task_type="RETRIEVAL_DOCUMENT")
    await _ensure_collection(COLLECTION, len(vectors[0]))
    for point, vector in zip(points, vectors):
        point["vector"] = vector
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.put(
            f"{QDRANT}/collections/{COLLECTION}/points?wait=true",
            json={"points": points},
        )
        response.raise_for_status()
    return len(points)


def _access_filter(user: dict) -> dict:
    clauses = [
        {"key": "status", "match": {"value": "current"}},
    ]
    visible = [
        {"key": "scope", "match": {"value": "public"}},
        {"must": [
            {"key": "scope", "match": {"value": "tenant"}},
            {"key": "tenant_id", "match": {"value": user["tenant_id"]}},
        ]},
    ]
    if user["role"] == "operator":
        visible.append({"must": [
            {"key": "scope", "match": {"value": "operator"}},
            {"key": "tenant_id", "match": {"value": user["tenant_id"]}},
        ]})
    return {"must": clauses, "should": visible}


async def search_knowledge(query: str, user: dict, config: dict, limit: int | None = None) -> list[dict]:
    vector = (await embed([query], task_type="RETRIEVAL_QUERY"))[0]
    payload_filter = _access_filter(user)
    async with httpx.AsyncClient(timeout=25) as client:
        response = await client.post(
            f"{QDRANT}/collections/{COLLECTION}/points/query",
            json={
                "query": vector, "filter": payload_filter,
                "limit": limit or config["retrieval"]["top_k"],
                "with_payload": True, "with_vector": False,
            },
        )
        response.raise_for_status()
    result = response.json().get("result", {})
    points = result.get("points", result if isinstance(result, list) else [])
    docs = []
    for point in points:
        item = point["payload"]
        docs.append({**item, "score": float(point.get("score", 0.0))})
    if config["retrieval"].get("rerank_title_match"):
        terms = {word for word in re.findall(r"[a-zа-яё0-9]+", query.lower()) if len(word) >= 4}

        def title_overlap(title: str) -> int:
            title_terms = re.findall(r"[a-zа-яё0-9]+", title.lower())
            return sum(
                any(
                    min(len(term), len(candidate)) >= 4
                    and (term.startswith(candidate[:4]) or candidate.startswith(term[:4]))
                    for candidate in title_terms
                )
                for term in terms
            )

        docs.sort(
            key=lambda doc: (
                doc["score"] + 0.12 * title_overlap(doc["title"]),
                doc["score"],
            ),
            reverse=True,
        )
    return docs


async def index_memory(user_id: str, memory_key: str, value: str, version: int) -> None:
    vector = (await embed(
        [f"{memory_key}: {value}"], task_type="RETRIEVAL_DOCUMENT"
    ))[0]
    await _ensure_collection(MEMORY_COLLECTION, len(vector))
    point_id = str(uuid.uuid5(NAMESPACE, f"memory:{user_id}:{memory_key}:{version}"))
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.put(
            f"{QDRANT}/collections/{MEMORY_COLLECTION}/points?wait=true",
            json={"points": [{
                "id": point_id, "vector": vector,
                "payload": {"user_id": user_id, "memory_key": memory_key, "version": version},
            }]},
        )
        response.raise_for_status()


async def search_memory(query: str, user_id: str, store, limit: int = 8) -> list[dict]:
    async with store.connection() as conn:
        current_memories = await conn.fetch(
            "SELECT memory_key,version FROM memories "
            "WHERE user_id=$1 AND deleted=FALSE",
            user_id,
        )
    if not current_memories:
        return []
    vector = (await embed([query], task_type="RETRIEVAL_QUERY"))[0]
    current_versions = [
        {"must": [
            {"key": "memory_key", "match": {"value": row["memory_key"]}},
            {"key": "version", "match": {"value": row["version"]}},
        ]}
        for row in current_memories
    ]
    async with httpx.AsyncClient(timeout=25) as client:
        response = await client.post(
            f"{QDRANT}/collections/{MEMORY_COLLECTION}/points/query",
            json={
                "query": vector, "limit": min(limit, len(current_memories)),
                "filter": {
                    "must": [{"key": "user_id", "match": {"value": user_id}}],
                    "should": current_versions,
                },
                "with_payload": True,
            },
        )
        response.raise_for_status()
    result = response.json().get("result", {})
    points = result.get("points", result if isinstance(result, list) else [])
    fresh: list[dict] = []
    # PostgreSQL is authoritative: stale/deleted vector results never enter model context.
    async with store.connection() as conn:
        for point in points:
            meta = point.get("payload", {})
            row = await conn.fetchrow(
                "SELECT memory_key,value,version FROM memories "
                "WHERE user_id=$1 AND memory_key=$2 AND version=$3 AND deleted=FALSE",
                user_id, meta.get("memory_key"), meta.get("version"),
            )
            if row:
                fresh.append(dict(row))
    return fresh


async def rebuild_memory_index(store) -> int:
    async with store.connection() as conn:
        rows = await conn.fetch(
            "SELECT user_id,memory_key,value,version FROM memories WHERE deleted=FALSE"
        )
    for row in rows:
        await index_memory(row["user_id"], row["memory_key"], row["value"], row["version"])
    return len(rows)


def format_retrieval(docs: list[dict]) -> str:
    return "\n\n".join(
        f'[source {item["document_id"]} v{item["version"]}]\n'
        f'Title: {item["title"]}\n{item["text"]}'
        for item in docs
    )
