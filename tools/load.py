"""Fixed-mixture concurrency test; stores every raw outcome and latency."""
import argparse
import concurrent.futures
import json
import os
import statistics
import time
import uuid
from pathlib import Path

import httpx


ROOT = Path(__file__).resolve().parents[1]
BASE_URL = os.getenv("APP_URL", "http://localhost:8000").rstrip("/")
TOKEN = os.getenv("API_TOKEN_ALICE", "local-alice-token")
MIX = [
    "Сколько версий файла доступно на Team?",
    "Сколько дней хранится корзина на Team?",
    "Каков лимит одного файла на Team?",
    "Доступен ли официальный клиент NimbusDesk для Linux?",
    "Обязателен ли пароль для публичной ссылки?",
]


def request_once(index: int, concurrency: int) -> dict:
    session = f"load-{uuid.uuid4().hex}"
    started = time.perf_counter()
    first_text = None
    text = ""
    error = None
    status = 0
    request_id = None
    trace_id = None
    try:
        with httpx.stream(
            "POST", f"{BASE_URL}/v1/chat",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={"session_id": session, "message": MIX[index % len(MIX)], "config_name": os.getenv("CONFIG_NAME", "baseline")},
            timeout=100,
        ) as response:
            status = response.status_code
            response.raise_for_status()
            event = None
            for line in response.iter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:") and event == "token":
                    data = json.loads(line[5:].strip())
                    if data.get("text"):
                        if first_text is None:
                            first_text = time.perf_counter()
                        text += data["text"]
                elif line.startswith("data:") and event == "meta":
                    data = json.loads(line[5:].strip())
                    request_id = data.get("request_id")
                    trace_id = data.get("trace_id")
                elif line.startswith("data:") and event == "error":
                    error = line[5:].strip()
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    ended = time.perf_counter()
    return {
        "index": index, "concurrency": concurrency, "status": status,
        "request_id": request_id, "trace_id": trace_id,
        "success": bool(text) and error is None,
        "first_text_ms": round((first_text - started) * 1000, 3) if first_text else None,
        "duration_ms": round((ended - started) * 1000, 3),
        "error": error, "prompt": MIX[index % len(MIX)], "output_chars": len(text),
    }


def quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    low, high = int(pos), min(int(pos) + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--concurrency", type=int, choices=[1, 4, 8], required=True)
    parser.add_argument("--requests", type=int, default=30)
    parser.add_argument("--warmup", type=int, default=2)
    args = parser.parse_args()
    for index in range(args.warmup):
        request_once(index, args.concurrency)
    began = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        results = list(pool.map(
            lambda i: request_once(i, args.concurrency), range(args.requests)
        ))
    total_s = time.perf_counter() - began
    ttfts = [r["first_text_ms"] for r in results if r["first_text_ms"] is not None]
    durations = [r["duration_ms"] for r in results]
    summary = {
        "concurrency": args.concurrency, "requested": args.requests,
        "successes": sum(r["success"] for r in results),
        "errors": sum(not r["success"] for r in results),
        "p50_first_text_ms": quantile(ttfts, .50),
        "p95_first_text_ms": quantile(ttfts, .95),
        "p50_duration_ms": quantile(durations, .50),
        "p95_duration_ms": quantile(durations, .95),
        "throughput_per_second": round(args.requests / total_s, 4) if total_s else 0,
        "warmup_excluded": args.warmup,
        "note": f"p95 is highly uncertain at n={args.requests}; provider-side TTFT is not observable here.",
    }
    output = {"summary": summary, "results": results}
    out_dir = ROOT / "reports" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"load-c{args.concurrency}-{int(time.time())}.json"
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"Raw results: {path}")


if __name__ == "__main__":
    main()
