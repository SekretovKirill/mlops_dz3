"""Small streaming CLI for development and demonstrations."""
import argparse
import json
import os
import uuid

import httpx


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--user", choices=["alice", "anton", "olga", "boris"], default="alice")
    parser.add_argument("--session", default=f"cli-{uuid.uuid4().hex[:8]}")
    parser.add_argument("--config", choices=["baseline", "candidate"], default="baseline")
    args = parser.parse_args()
    token = os.getenv(f"API_TOKEN_{args.user.upper()}", f"local-{args.user}-token")
    print(f"Session: {args.session}. Ctrl+C to exit.")
    with httpx.Client(timeout=None) as client:
        while True:
            prompt = input("you> ").strip()
            if not prompt:
                continue
            with client.stream(
                "POST", os.getenv("APP_URL", "http://localhost:8000").rstrip("/") + "/v1/chat",
                headers={"Authorization": f"Bearer {token}"},
                json={"session_id": args.session, "message": prompt, "config_name": args.config},
            ) as response:
                response.raise_for_status()
                event = None
                for line in response.iter_lines():
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data = json.loads(line[5:].strip())
                        if event == "token":
                            print(data.get("text", ""), end="", flush=True)
                        elif event == "meta":
                            print(f"\n[trace {data['trace_id']}]")
                        elif event == "error":
                            print(f"\n[error: {data.get('message')}]")
                print()


if __name__ == "__main__":
    main()
