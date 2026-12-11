"""Targeted E2E check for steel amount question grounding."""

from __future__ import annotations

import json
from pathlib import Path
import time

import requests

BASE_URL = "http://localhost:8000"


def main() -> int:
    project = requests.post(
        f"{BASE_URL}/api/v1/projects",
        json={"name": "steel-check", "description": "steel amount check", "address": "Luxembourg"},
        timeout=30,
    ).json()
    project_id = int(project["id"])

    repo_root = Path(__file__).resolve().parents[1]
    ifc_path = repo_root / "data" / "samples" / "ifc" / "building_sample.ifc"
    with ifc_path.open("rb") as handle:
        file_payload = requests.post(
            f"{BASE_URL}/api/v1/projects/{project_id}/files",
            files={"uploaded_file": (ifc_path.name, handle)},
            timeout=30,
        ).json()
    file_id = int(file_payload["id"])

    status = {}
    for _ in range(90):
        status = requests.get(f"{BASE_URL}/api/v1/projects/{project_id}/files/{file_id}/status", timeout=30).json()
        if status.get("status") in {"success", "failed", "partial"}:
            break
        time.sleep(2)

    chat = requests.post(
        f"{BASE_URL}/api/v1/projects/{project_id}/chat",
        json={"question": "what amount of steel?"},
        timeout=60,
    )
    payload = chat.json() if "application/json" in chat.headers.get("content-type", "") else {"raw": chat.text}
    print(json.dumps({"project_id": project_id, "status": status, "chat_status": chat.status_code, "chat": payload}, indent=2))

    answer = str(payload.get("answer", "")).lower()
    ok = chat.status_code == 200 and "steel" in answer and ("m3" in answer or "volume" in answer)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
