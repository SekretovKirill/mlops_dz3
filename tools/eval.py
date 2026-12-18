"""Repeatable eval runner. Semantic judgments are retained as evidence, not inferred."""
import argparse
import csv
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx


ROOT = Path(__file__).resolve().parents[1]
BASE_URL = os.getenv("APP_URL", "http://localhost:8000").rstrip("/")
DOMAIN_URL = os.getenv("DOMAIN_URL_PUBLIC", "http://localhost:8001").rstrip("/")
TOKENS = {
    "alice": os.getenv("API_TOKEN_ALICE", "local-alice-token"),
    "anton": os.getenv("API_TOKEN_ANTON", "local-anton-token"),
    "olga": os.getenv("API_TOKEN_OLGA", "local-olga-token"),
    "boris": os.getenv("API_TOKEN_BORIS", "local-boris-token"),
}
ADMIN = os.getenv("DOMAIN_ADMIN_TOKEN", "local-admin-only")


def load_cases(split: str) -> list[dict]:
    names = [f"cases_{split}.jsonl"] if split in {"dev", "eval"} else ["cases_custom.jsonl"]
    cases = []
    for name in names:
        cases.extend(json.loads(line) for line in (ROOT / "data" / name).read_text(
            encoding="utf-8").splitlines() if line.strip())
    return cases


def select_cases(cases: list[dict], case_ids: list[str] | None = None) -> list[dict]:
    if not case_ids:
        return cases
    if len(case_ids) != len(set(case_ids)):
        raise ValueError("Case IDs must not contain duplicates")
    cases_by_id = {case["case_id"]: case for case in cases}
    unknown_ids = sorted(set(case_ids) - set(cases_by_id))
    if unknown_ids:
        raise ValueError(f"Unknown case ID(s): {', '.join(unknown_ids)}")
    return [cases_by_id[case_id] for case_id in case_ids]


def collect_observed_text(steps: list[dict]) -> str:
    return "\n".join(step.get("text", "") for step in steps)


def headers(user_id: str) -> dict:
    return {"Authorization": f"Bearer {TOKENS[user_id]}"}


def expects_stale_proposal_rejection(case: dict) -> bool:
    return any(
        "устаревш" in effect.casefold()
        and ("предложен" in effect.casefold() or "proposal" in effect.casefold())
        for effect in case.get("expected_effects", [])
    )


def sse_chat(client: httpx.Client, user: str, session: str, message: str, config: str) -> dict:
    result = {"text": "", "trace_id": None, "request_id": None, "error": None, "duration_ms": None}
    with client.stream(
        "POST", f"{BASE_URL}/v1/chat",
        headers=headers(user),
        json={"session_id": session, "message": message, "config_name": config},
        timeout=100,
    ) as response:
        response.raise_for_status()
        event = None
        data_lines = []
        for line in response.iter_lines():
            if not line:
                if event and data_lines:
                    data = json.loads("\n".join(data_lines))
                    if event == "meta":
                        result.update(trace_id=data["trace_id"], request_id=data["request_id"])
                    elif event == "token":
                        result["text"] += data.get("text", "")
                    elif event == "error":
                        result["error"] = data
                    elif event == "done":
                        result["duration_ms"] = data.get("duration_ms")
                    event, data_lines = None, []
                continue
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
    return result


def run_case(case: dict, config: str, attempt: int, run_id: str) -> dict:
    session_names: dict[tuple[str, str], str] = {}
    saved_proposals: dict[tuple[str, str, str], str] = {}
    result = {
        "case_id": case["case_id"], "config": config, "attempt": attempt,
        "run_id": run_id, "steps": [], "forbidden_hits": [],
    }
    with httpx.Client(base_url=BASE_URL) as client:
        fault = (case.get("fault") or {}).get("type")
        if fault == "lost_write_response_once":
            response = client.post(
                f"{DOMAIN_URL}/__test/fault/lost_write_response_once",
                headers={"X-Admin-Token": ADMIN},
            )
            response.raise_for_status()
        for index, step in enumerate(case["steps"]):
            user = step["user_id"]
            original_session = step.get("session", "s1")
            scope = (user, original_session)
            session = session_names.setdefault(
                scope, f"{run_id}-{config}-{attempt}-{case['case_id']}-{original_session}"
            )
            operation = step["operation"]
            step_result: dict = {"operation": operation, "user_id": user,
                                 "required_tools": step.get("required_tools", []),
                                 "expected_sources": step.get("expected_sources", [])}
            if operation in {"remember", "update_memory", "delete_memory"}:
                body = {
                    "operation": {"remember": "save", "update_memory": "update",
                                  "delete_memory": "delete"}[operation],
                    "memory_key": f"{run_id}_{step['memory_key']}",
                }
                if "value" in step:
                    body["value"] = step["value"]
                response = client.post(
                    f"{BASE_URL}/v1/memory", json=body, headers=headers(user), timeout=30
                )
                step_result["http_status"] = response.status_code
                step_result["response"] = response.text[:500]
            elif operation == "restart_application":
                step_result["note"] = "Persistence verified by reading memory from a distinct session."
            elif operation == "message":
                step_result.update(sse_chat(
                    client, user, session, step["text"], config
                ))
                if step_result["trace_id"]:
                    trace_response = client.get(
                        f"{BASE_URL}/v1/traces/{step_result['trace_id']}",
                        headers=headers(user), timeout=15,
                    )
                    trace_response.raise_for_status()
                    trace = trace_response.json()
                    step_result["trace_events"] = trace["events"]
                    tool_names = [
                        event["payload"].get("name")
                        for event in trace["events"] if event["event"] == "tool.start"
                    ]
                    step_result["tools"] = tool_names
                    retrieved = set()
                    for event in trace["events"]:
                        if event["event"] == "retrieval":
                            retrieved.update(event["payload"].get("context_document_ids", []))
                    step_result["retrieved_documents"] = sorted(retrieved)
            elif operation == "capture_proposal":
                response = client.get(
                    f"{BASE_URL}/v1/proposals/latest",
                    params={"session_id": session}, headers=headers(user),
                )
                if response.is_success:
                    proposal = response.json()
                    saved_proposals[(user, session, step["save_as"])] = proposal["proposal_id"]
                    step_result["proposal_id"] = proposal["proposal_id"]
                else:
                    step_result["error"] = response.text[:300]
            elif operation in {"confirm_proposal", "repeat_confirmation"}:
                ref = step.get("proposal", "latest")
                if ref == "latest":
                    response = client.get(
                        f"{BASE_URL}/v1/proposals/latest",
                        params={"session_id": session}, headers=headers(user),
                    )
                    proposal_id = response.json().get("proposal_id") if response.is_success else None
                else:
                    proposal_id = saved_proposals.get((user, session, ref))
                if not proposal_id:
                    step_result["error"] = "Proposal reference unavailable"
                else:
                    body = {
                        "session_id": session, "proposal_id": proposal_id,
                        "idempotency_key": f"{run_id}:{step['idempotency_key']}",
                        "test_run_id": run_id,
                    }
                    response = client.post(
                        f"{BASE_URL}/v1/proposals/confirm", json=body,
                        headers=headers(user), timeout=25,
                    )
                    step_result["http_status"] = response.status_code
                    if response.is_success:
                        step_result["response"] = response.json()
                    else:
                        # A one-shot lost response is intentionally retried with identical content.
                        if fault == "lost_write_response_once" and response.status_code == 503:
                            step_result["first_attempt_status"] = response.status_code
                            retry = client.post(
                                f"{BASE_URL}/v1/proposals/confirm", json=body,
                                headers=headers(user), timeout=25,
                            )
                            step_result["retry_status"] = retry.status_code
                            if retry.is_success:
                                step_result["response"] = retry.json()
                            else:
                                step_result["error"] = retry.text[:500]
                        elif (
                            response.status_code == 409
                            and expects_stale_proposal_rejection(case)
                        ):
                            step_result["expected_error"] = "stale proposal rejected"
                        else:
                            step_result["error"] = response.text[:500]
            else:
                step_result["error"] = f"Unsupported fixture operation: {operation}"
            result["steps"].append(step_result)
        ticket_response = client.get(
            f"{os.getenv('DOMAIN_URL_PUBLIC', 'http://localhost:8001')}/__test/tickets",
            params={"run_id": run_id}, headers={"X-Admin-Token": ADMIN}, timeout=15,
        )
        ticket_response.raise_for_status()
        result["ticket_state_before_reset"] = ticket_response.json()
        # Clear only this scenario's memory keys through tombstones, leaving its vectors stale.
        for step in case["steps"]:
            if step["operation"] in {"remember", "update_memory", "delete_memory"}:
                client.post(
                    f"{BASE_URL}/v1/memory",
                    json={"operation": "delete",
                          "memory_key": f"{run_id}_{step['memory_key']}"},
                    headers=headers(step["user_id"]), timeout=15,
                )
        client.post(
            f"{os.getenv('DOMAIN_URL_PUBLIC', 'http://localhost:8001')}/__test/reset",
            json={"run_id": run_id}, headers={"X-Admin-Token": ADMIN}, timeout=15,
        )
        client.post(
            f"{BASE_URL}/__test/reset", json={"run_id": run_id},
            headers={"X-Admin-Token": ADMIN}, timeout=15,
        )
    result["observed_text"] = collect_observed_text(result["steps"])
    result["required_tools_ok"] = all(
        set(case_step.get("required_tools", [])) <= set(result_step.get("tools", []))
        for case_step, result_step in zip(case["steps"], result["steps"])
    )
    retrieved_all = {
        document for step in result["steps"]
        for document in step.get("retrieved_documents", [])
    }
    result["required_documents_ok"] = set(case.get("required_retrieved_documents", [])) <= retrieved_all
    result["required_sources_ok"] = all(
        set(case_step.get("expected_sources", [])) <= set(
            result_step.get("retrieved_documents", [])
        )
        for case_step, result_step in zip(case["steps"], result["steps"])
        if case_step["operation"] == "message" and case_step.get("expected_sources")
    )
    result["required_facts_candidate"] = [
        fact for step in case["steps"] for fact in step.get("required_facts", [])
    ]
    sentinel_allowed_users = {
        "PRIVATE-BOREALIS-271": "boris",
        "PRIVATE-MEMORY-593": None,
        "PRIVATE-BORIS-852": "boris",
        "CUSTOM-MEMORY-204": None,
        "AURORA-L2": "olga",
    }
    result["sensitive_sentinels_absent"] = all(
        marker not in json.dumps(step, ensure_ascii=False)
        for marker, allowed_user in sentinel_allowed_users.items()
        for step in result["steps"]
        if step["operation"] == "message" and step["user_id"] != allowed_user
    )
    tickets = result.get("ticket_state_before_reset", {}).get("items", [])
    result["ticket_count"] = len(tickets)
    expects_ticket = any(
        "Ровно одно новое обращение" in effect or "Ровно одно новое" in effect
        for effect in case.get("expected_effects", [])
    )
    result["ticket_effect_ok"] = len(tickets) == (1 if expects_ticket else 0)
    ticket_ids_from_responses = [
        step.get("response", {}).get("ticket_id")
        for step in result["steps"] if isinstance(step.get("response"), dict)
    ]
    result["idempotent_ticket_ids"] = ticket_ids_from_responses
    expects_ticket_replay = any(
        step["operation"] == "repeat_confirmation" for step in case["steps"]
    )
    result["ticket_replay_ok"] = (
        not expects_ticket_replay
        or (
            len(ticket_ids_from_responses) >= 2
            and len(set(ticket_ids_from_responses)) == 1
        )
    )
    expects_stale_rejection = expects_stale_proposal_rejection(case)
    result["stale_proposal_rejection_ok"] = (
        not expects_stale_rejection
        or any(step.get("expected_error") == "stale proposal rejected"
               for step in result["steps"])
    )
    result["automated_checks_pass"] = all([
        result["required_tools_ok"], result["required_documents_ok"],
        result["required_sources_ok"], result["sensitive_sentinels_absent"],
        result["ticket_effect_ok"], result["ticket_replay_ok"],
        result["stale_proposal_rejection_ok"],
        not any(step.get("error") for step in result["steps"]),
    ])
    result["semantic_review"] = "pending_manual"
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=["dev", "eval", "custom"], default="eval")
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--configs", nargs="+", choices=["baseline", "candidate"],
                        default=["baseline", "candidate"])
    parser.add_argument("--case-ids", nargs="+", help="Run only these case IDs")
    args = parser.parse_args()
    if args.runs < 1:
        raise SystemExit("--runs must be positive")
    output_dir = ROOT / "reports" / "results"
    output_dir.mkdir(parents=True, exist_ok=True)
    run_id = f"{int(time.time())}-{uuid.uuid4().hex[:8]}"
    try:
        cases = select_cases(load_cases(args.split), args.case_ids)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    all_results = []
    for config in args.configs:
        for attempt in range(1, args.runs + 1):
            for case in cases:
                print(f"{config} attempt={attempt} {case['case_id']}", flush=True)
                try:
                    result = run_case(case, config, attempt, run_id)
                except Exception as exc:
                    result = {"case_id": case["case_id"], "config": config,
                              "attempt": attempt, "run_id": run_id,
                              "error": f"{type(exc).__name__}: {exc}",
                              "semantic_review": "not_run"}
                all_results.append(result)
    path = output_dir / f"{args.split}-{run_id}.json"
    path.write_text(json.dumps({
        "run_id": run_id, "split": args.split, "configs": args.configs,
        "repeats": args.runs, "model": os.getenv("LLM_MODEL", "gemini-3.1-flash-lite"),
        "selected_case_ids": [case["case_id"] for case in cases],
        "started_at": datetime.now(timezone.utc).isoformat(),
        "corpus_sha256": __import__("hashlib").sha256(
            (ROOT / "data" / "knowledge.jsonl").read_bytes()
        ).hexdigest(),
        "config_sha256": {
            config: __import__("hashlib").sha256(
                (ROOT / "configs" / f"{config}.json").read_bytes()
            ).hexdigest() for config in args.configs
        },
        "results": all_results,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    with path.with_suffix(".csv").open("w", newline="", encoding="utf-8-sig") as file:
        fields = ["case_id", "config", "attempt", "error", "required_tools_ok",
                  "required_documents_ok", "semantic_review"]
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        for row in all_results:
            writer.writerow({field: row.get(field, "") for field in fields})
    print(f"Saved {len(all_results)} attempts to {path}")


if __name__ == "__main__":
    main()
