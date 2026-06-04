Change Request — Product Readiness
Motivation
A code review of the current state identified five issues that affect correctness, credibility, and
first-use experience:

The app crashes silently on first load — projects exist in the DB but the frontend cannot
retrieve them.
A frontend API call (getSuggestions) targets a non-existent backend endpoint — console error
on every chat component mount.
No RAG output evaluation — the product brief explicitly scores "evaluation of outputs, awareness
of limits".
README references demo assets (screenshots, video) that do not exist — breaks credibility on
first read.
User persona is vague — "inspector or asset manager" without a concrete workflow narrative.


Changes Required
1. Fix first-load: projects not found on fresh start  ⚠️ Priority
Root cause (suspected): init_db() is not called inside the FastAPI lifespan, so tables may
not exist when the first request arrives — or the SQLite file path differs between the process that
ran migrations and the one serving requests.
File: backend/main.py
pythonfrom contextlib import asynccontextmanager
from backend.db.database import init_db, get_db_connection

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()          # ensure all tables exist before accepting requests
    yield

app = FastAPI(lifespan=lifespan)
Also verify the DB path is resolved from an absolute root (e.g. Path(__file__).parent.parent / "data" / "building_intelligence.sqlite3") so it is consistent whether the app is started from the
repo root, from backend/, or from inside Docker.
Acceptance criteria:

docker-compose up followed by GET /api/v1/projects returns [] (empty list, not 404/500).
Existing projects survive a container restart.
No no such table error in logs on startup.


2. Add GET /api/v1/projects/{id}/chat/suggestions endpoint
File: backend/api/routes/chat.py
The frontend calls this on mount with retry: false; a 404 currently produces a console error
before the first message is sent.
python@router.get("/{project_id}/chat/suggestions")
def get_suggestions(project_id: int, conn=Depends(get_db)):
    project = db.get_project(conn, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    return {
        "suggestions": [
            "What structural defects were observed on the upper floors?",
            "What is the estimated embodied carbon of this building?",
            "Which materials are most at risk of corrosion?",
        ]
    }
Acceptance criteria:

GET /api/v1/projects/{id}/chat/suggestions returns HTTP 200 with a suggestions array of 3
strings for an existing project.
No console error on chat component mount.


3. Add RAG quality test cases
File: tests/unit/test_chain_quality.py (new file)
Documents expected RAG behaviour per question type — directly addresses the brief criterion
"evaluation of outputs, awareness of limits".
Each case must:

Provide a question and a mock retrieval context.
Assert the answer contains expected keywords OR triggers the grounded fallback.
Assert route_used is the expected tool.

python"""
RAG quality test cases — documents expected answer behaviour per question type.

Not integration tests: LLM response is mocked, making cases fast and reproducible
without a live API key.
"""

import pytest
from unittest.mock import patch

CASES = [
    {
        "question": "What is the embodied carbon of the building?",
        "expected_route": "carbon_summary",
        "must_contain": ["kgCO2e", "concrete"],
    },
    {
        "question": "Which defects were observed on the 2nd floor?",
        "expected_route": "vector_search",
        "must_contain": ["floor", "defect"],
    },
    {
        "question": "What is the total floor area and embodied carbon?",
        "expected_route": "multi_tool",
        "must_contain": ["m²", "kgCO2e"],
    },
    {
        "question": "Tell me about the Eiffel Tower",
        "expected_route": "grounded_fallback",
        "must_contain": [],  # expects graceful "no data" response
    },
]

@pytest.mark.parametrize("case", CASES, ids=[c["question"][:40] for c in CASES])
def test_routing_and_content(case):
    # Mock run_chat_graph and assert route + content keywords
    ...
Acceptance criteria:

File exists, contains ≥ 4 parametrized cases, passes with
uv run pytest tests/unit/test_chain_quality.py.


4. Add demo screenshots
Directory: docs/assets/
FileContentdocs/assets/chat-ui.pngChat interface with a real question and a sourced answer visibledocs/assets/carbon-dashboard.pngCarbon dashboard with at least one IFC file ingested
Update README.md — replace placeholder lines in ## Demo Assets:
markdown## Demo Assets

### Chat interface
![Chat UI](docs/assets/chat-ui.png)

### Carbon dashboard
![Carbon Dashboard](docs/assets/carbon-dashboard.png)
Acceptance criteria:

Both files exist and are committed.
README ## Demo Assets shows embedded images, no (to add) placeholder.


5. Sharpen the user persona in README
File: README.md, section ## The problem
Replace the generic framing with a concrete persona and workflow pain point (3–5 sentences):
markdown## The problem

Marc is a building inspector at SECO. Every week he receives 2–3 new dossiers: a PDF inspection
report from a previous visit, an IFC model from the architect, and a cadastral extract. To answer
a client question like "is the 2nd-floor slab at risk?" he manually cross-references three
documents — a process that takes 20–40 minutes per question.

Building Intelligence gives Marc a single chat interface over all three sources. He uploads the
files once; the system answers in seconds with traceable citations.
Acceptance criteria:

## The problem names a concrete persona with a specific workflow pain point.


Summary
#ChangePriority1Fix first-load / init_db() at startup🔴 High2Add chat/suggestions endpoint🟠 Medium3RAG quality test cases🟠 Medium4Demo screenshots🟡 Low5Persona in README🟡 Low

Notes

Fix #1 before anything else — a broken first load blocks every manual test and demo.
The suggestions endpoint is intentionally hardcoded for MVP; a v2 could derive suggestions from
ingested chunk metadata.
Screenshots must show real ingested data (≥ 1 PDF + 1 IFC) to be credible.
The persona text is illustrative — adjust name/details to match the sample data used for the demo.
Géoportail cadastral data integration is tracked in a separate ticket.