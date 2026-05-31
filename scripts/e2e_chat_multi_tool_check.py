"""Multi-question E2E test to validate tool usage and grounded chat behavior."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import requests

BASE_URL = "http://localhost:8000"
TIMEOUT_SECONDS = 30
POLL_SECONDS = 2
MAX_POLLS = 90


def _post_json(path: str, payload: dict[str, Any]) -> requests.Response:
    return requests.post(
        f"{BASE_URL}{path}",
        json=payload,
        headers={"Content-Type": "application/json"},
        timeout=TIMEOUT_SECONDS,
    )


def _poll_file_status(project_id: int, file_id: int) -> dict[str, Any]:
    endpoint = f"/api/v1/projects/{project_id}/files/{file_id}/status"
    latest: dict[str, Any] = {}
    for _ in range(MAX_POLLS):
        response = requests.get(f"{BASE_URL}{endpoint}", timeout=TIMEOUT_SECONDS)
        response.raise_for_status()
        latest = response.json()
        status = str(latest.get("status", "")).lower()
        if status in {"success", "partial", "failed"}:
            return latest
        time.sleep(POLL_SECONDS)
    return latest


def _upload_file(project_id: int, sample_path: Path) -> tuple[int, dict[str, Any]]:
    with sample_path.open("rb") as handle:
        response = requests.post(
            f"{BASE_URL}/api/v1/projects/{project_id}/files",
            files={"uploaded_file": (sample_path.name, handle)},
            timeout=TIMEOUT_SECONDS,
        )
    response.raise_for_status()
    payload = response.json()
    file_id = int(payload["id"])
    status = _poll_file_status(project_id, file_id)
    return file_id, status


def _ask(project_id: int, question: str) -> tuple[int, dict[str, Any]]:
    response = _post_json(f"/api/v1/projects/{project_id}/chat", {"question": question})
    if response.headers.get("content-type", "").startswith("application/json"):
        return response.status_code, response.json()
    return response.status_code, {"raw_text": response.text}


def main() -> int:
    project_resp = _post_json(
        "/api/v1/projects",
        {
            "name": "multi-tool-e2e",
            "description": "Validate tool usage across question types.",
            "address": "10 Rue du Test, Luxembourg",
        },
    )
    project_resp.raise_for_status()
    project = project_resp.json()
    project_id = int(project["id"])

    repo_root = Path(__file__).resolve().parents[1]
    ifc_path = repo_root / "data" / "samples" / "ifc" / "building_sample.ifc"
    pdf_path = repo_root / "data" / "samples" / "pdf" / "inspection_report_1.pdf"
    ifc_file_id, ifc_status = _upload_file(project_id, ifc_path)
    pdf_file_id, pdf_status = _upload_file(project_id, pdf_path)

    checks = [
        {
            "id": "materials_list",
            "question": "What are the different materials of the building?",
            "allowed_routes": {"grounded_fallback", "vector_search", "sql_query"},
            "must_contain_any": ["concrete", "steel"],
        },
        {
            "id": "steel_amount",
            "question": "What amount of steel is in this building?",
            "allowed_routes": {"grounded_fallback", "sql_query"},
            "must_contain_any": ["steel", "m3", "volume"],
        },
        {
            "id": "carbon_summary",
            "question": "Give me a carbon summary by material for this project.",
            "allowed_routes": {"carbon_summary", "multi_tool", "grounded_fallback"},
            "must_contain_any": ["carbon", "kgco2e", "material"],
        },
        {
            "id": "pdf_defects",
            "question": "What defects are mentioned in the uploaded inspection report?",
            "allowed_routes": {"vector_search", "grounded_fallback", "multi_tool"},
            "must_contain_any": ["defect", "crack", "report", "inspection"],
        },
    ]

    results: list[dict[str, Any]] = []
    failures: list[str] = []

    for item in checks:
        status_code, payload = _ask(project_id, item["question"])
        route = str(payload.get("route_used", ""))
        answer = str(payload.get("answer", ""))
        answer_lc = answer.lower()

        passed = True
        reasons: list[str] = []
        if status_code != 200:
            passed = False
            reasons.append(f"chat status {status_code}")
        if route not in item["allowed_routes"]:
            passed = False
            reasons.append(f"unexpected route '{route}'")
        if not any(token in answer_lc for token in item["must_contain_any"]):
            passed = False
            reasons.append("answer missing expected domain terms")
        if not payload.get("sources"):
            passed = False
            reasons.append("no sources returned")
        if any(
            bad in answer_lc
            for bad in ("api.example.com", "your_api_key", "hypothetical example", "wikipedia")
        ):
            passed = False
            reasons.append("hallucinated external references")

        record = {
            "id": item["id"],
            "question": item["question"],
            "status_code": status_code,
            "route_used": route,
            "sources_count": len(payload.get("sources", [])) if isinstance(payload, dict) else 0,
            "answer_preview": answer[:220],
            "passed": passed,
            "reasons": reasons,
        }
        results.append(record)
        if not passed:
            failures.append(item["id"])

    report = {
        "project_id": project_id,
        "uploads": [
            {"file_id": ifc_file_id, "filename": ifc_path.name, "status": ifc_status},
            {"file_id": pdf_file_id, "filename": pdf_path.name, "status": pdf_status},
        ],
        "checks": results,
        "all_passed": len(failures) == 0,
        "failed_checks": failures,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
