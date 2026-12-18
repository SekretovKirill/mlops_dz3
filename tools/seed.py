import json
import os

import httpx


def main():
    base_url = os.getenv("APP_URL", "http://localhost:8000").rstrip("/")
    token = os.environ.get("DOMAIN_ADMIN_TOKEN", "local-admin-only")
    response = httpx.post(
        f"{base_url}/admin/seed",
        headers={"X-Admin-Token": token},
        timeout=120,
    )
    response.raise_for_status()
    print(json.dumps(response.json(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
