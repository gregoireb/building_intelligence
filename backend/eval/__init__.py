"""Citation-grounded QA evaluation harness (retrieval + optional LLM answer metrics).

Lives in the backend package (not under tests/) because it is a tool in its own right:
it is run from the CLI (`python -m backend.eval`) to compare embedding models and answer
policies, reuses the production pipeline unchanged, and is also exercised by pytest.
See docs/eval.md.
"""
