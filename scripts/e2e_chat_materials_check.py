"""End-to-end API check for project creation, ingestion, and chat response.

Flow:
1. Create project
2. Upload one IFC + one PDF sample
3. Poll pipeline status until terminal state
4. Ask chat question about building materials
5. Print a compact report for debugging
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import requests

BASE_URL = "http://localhost:8000"
TIMEOUT_SECONDS = 30
POLL_SECONDS = 2
MAX_POLLS = 90

PROJECT_PAYLOAD = {
    "name": "new project",
    "description": "E2E test project for ingestion and chat.",
    "address": "10 Rue du Test, Luxembourg",
}

QUESTION = "What are the different materials of the building"
MATERIAL_HINTS = ("concrete", "steel", "glass", "timber", "wood", "aluminum", "brick")
IRRELEVANT_PATTERNS = (
    "i'm not able to access",
    "document ai",
    "google cloud",
    "service_account",
    "path_to_your_service_account_key",
    "however, i need more information",
    "api.example.com",
    "your_api_key",
    "wikipedia",
    "hypothetical example",
)


def _require_file(path: Path) -> None:
    if not path.exists():
        raise FileNotFoundError(f"Missing required sample file: {path}")


def _request(method: str, url: str, **kwargs: Any) -> requests.Response:
    response = requests.request(method, url, timeout=TIMEOUT_SECONDS, **kwargs)
    return response


def _poll_file_status(project_id: int, file_id: int) -> dict[str, Any]:
    url = f"{BASE_URL}/api/v1/projects/{project_id}/files/{file_id}/status"
    last_payload: dict[str, Any] | None = None
    for _ in range(MAX_POLLS):
        response = _request("GET", url)
        response.raise_for_status()
        payload = response.json()
        last_payload = payload
        status = str(payload.get("status", "")).lower()
        if status in {"success", "partial", "failed"}:
            return payload
        time.sleep(POLL_SECONDS)
    return last_payload or {"status": "timeout", "error_msg": "status poll timeout"}


def main() -> int:
    project_resp = _request(
        "POST",
        f"{BASE_URL}/api/v1/projects",
        json=PROJECT_PAYLOAD,
        headers={"Content-Type": "application/json"},
    )
    project_resp.raise_for_status()
    project = project_resp.json()
    project_id = int(project["id"])

    repo_root = Path(__file__).resolve().parents[1]
    ifc_path = repo_root / "data" / "samples" / "ifc" / "building_sample.ifc"
    pdf_path = repo_root / "data" / "samples" / "pdf" / "inspection_report_1.pdf"
    _require_file(ifc_path)
    _require_file(pdf_path)

    upload_results: list[dict[str, Any]] = []
    for sample_path in (ifc_path, pdf_path):
        with sample_path.open("rb") as file_handle:
            upload_resp = _request(
                "POST",
                f"{BASE_URL}/api/v1/projects/{project_id}/files",
                files={"uploaded_file": (sample_path.name, file_handle)},
            )
        upload_resp.raise_for_status()
        upload_payload = upload_resp.json()
        file_id = int(upload_payload["id"])
        status_payload = _poll_file_status(project_id, file_id)
        upload_results.append(
            {
                "file_id": file_id,
                "filename": sample_path.name,
                "pipeline_status": status_payload.get("status"),
                "chunk_count": status_payload.get("chunk_count"),
                "error_msg": status_payload.get("error_msg", ""),
                "run_at": status_payload.get("run_at"),
            }
        )

    chat_resp = _request(
        "POST",
        f"{BASE_URL}/api/v1/projects/{project_id}/chat",
        json={"question": QUESTION},
        headers={"Content-Type": "application/json"},
    )
    chat_status = chat_resp.status_code
    chat_payload: dict[str, Any]
    if chat_resp.headers.get("content-type", "").startswith("application/json"):
        chat_payload = chat_resp.json()
    else:
        chat_payload = {"raw_text": chat_resp.text}

    report = {
        "project_id": project_id,
        "uploads": upload_results,
        "chat_status_code": chat_status,
        "chat_payload": chat_payload,
    }

    relevance = {"passed": True, "reasons": []}
    if chat_status >= 400:
        relevance["passed"] = False
        relevance["reasons"].append("chat request failed")
    else:
        answer = str(chat_payload.get("answer", "")).strip().lower()
        if not answer:
            relevance["passed"] = False
            relevance["reasons"].append("empty answer")
        if any(pattern in answer for pattern in IRRELEVANT_PATTERNS):
            relevance["passed"] = False
            relevance["reasons"].append("answer contains irrelevant/hallucinated guidance")
        if "i will " in answer and "```" in answer:
            relevance["passed"] = False
            relevance["reasons"].append("answer provides speculative implementation plan instead of direct result")
        if not any(material in answer for material in MATERIAL_HINTS):
            relevance["passed"] = False
            relevance["reasons"].append("answer does not mention likely building materials")
        if not chat_payload.get("sources"):
            relevance["passed"] = False
            relevance["reasons"].append("answer has no sources")
    report["relevance_check"] = relevance
    print(json.dumps(report, indent=2, ensure_ascii=False))

    upload_failed = any(item["pipeline_status"] == "failed" for item in upload_results)
    chat_failed = chat_status >= 400
    relevance_failed = not bool(relevance["passed"])
    return 1 if (upload_failed or chat_failed or relevance_failed) else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except requests.RequestException as exc:
        print(f"E2E request failed: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
