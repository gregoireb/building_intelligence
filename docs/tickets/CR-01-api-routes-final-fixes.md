# Change Request — API Routes Final Fixes

## Motivation
Several issues remain in API routes that affect correctness, thread safety, and data integrity.

## Required Changes

1. ChatResponse `created_at` type mismatch  
Standardize on `datetime` in schema and route responses.

```python
from datetime import datetime
from pydantic import BaseModel, ConfigDict

class ChatResponse(BaseModel):
    model_config = ConfigDict(json_encoders={datetime: lambda v: v.isoformat()})
    created_at: datetime
```

2. `conn` shared across threads in `ask_project_chat`  
Do not use the request connection inside `asyncio.to_thread`; create a dedicated connection in the worker.

```python
async def ask_project_chat(...):
    def _run() -> dict:
        thread_conn = get_db_connection()
        try:
            return run_chat_graph(thread_conn, project_id, payload.question)
        finally:
            thread_conn.close()

    result = await asyncio.to_thread(_run)
```

3. `post_project` and `get_project_by_id` still have N+1  
Use one `COUNT` subquery helper (`get_project_with_file_count`) instead of `list_files(...)` per project.

```sql
SELECT p.*, COUNT(f.id) AS file_count
FROM projects p
LEFT JOIN files f ON f.project_id = p.id
WHERE p.id = ?
GROUP BY p.id
```

4. `delete_project_file` deletion order  
Delete disk file first, then DB row.

```python
delete_file_from_disk(...)
conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
conn.commit()
```

5. `ChatMessage.sources` explicit deserialization  
When DB returns string JSON, parse before model construction.

```python
import json

raw_sources = row.get("sources", "[]")
sources = json.loads(raw_sources) if isinstance(raw_sources, str) else raw_sources
```

## Acceptance Criteria

- `ChatResponse.created_at` is `datetime` with JSON encoder config.
- `run_chat_graph` is called with a thread-local dedicated DB connection.
- `post_project` and `get_project_by_id` use `COUNT` subquery helper (no `list_files` call).
- `delete_project_file` deletes disk file first, DB row second.
- `ChatMessage.sources` is explicitly deserialized from JSON string.
