"""Tenant-aware vector search: recall under RLS with one global HNSW index (plan step 8).

Reproduces the ADR 0001 spike with the production query (`search_similar_chunks`): tenant A owns
~99 % of the vectors, tenant B ~1 %. RLS and the project filter are applied after the HNSW scan,
so without pgvector iterative scans a small tenant silently gets fewer than k rows.
"""

from __future__ import annotations

import random
import re

import psycopg
import pytest

from backend.core.config import settings
from backend.core.embedding_constants import embedding_dimension_for_model
from backend.db.database import create_project, search_similar_chunks, vector_literal
from backend.db.tenancy import TenantContext, tenant_tx
from tests.conftest import SeededTenants, ThrowAwayDatabase

LARGE_TENANT_VECTORS = 10_000
SMALL_TENANT_VECTORS = 100  # 1 %
K = 10
N_QUERIES = 20
N_CLUSTERS = 200
NOISE = 0.5  # uniform noise width around a cluster centre (centre components are in [-0.5, 0.5])
HNSW_INDEX = "idx_chunk_embeddings_hnsw"


def _bulk_load(admin: psycopg.Connection, tenant: TenantContext, project_id: int, count: int) -> None:
    """Clustered vectors (topic-like structure, as real embeddings have) around `centers`."""
    admin.execute(
        "INSERT INTO chunks (tenant_id, project_id, source_type, text) "
        "SELECT %s, %s, 'pdf', 'chunk ' || g FROM generate_series(1, %s) g",
        (tenant.tenant_id, project_id, count),
    )
    admin.execute(
        """
        INSERT INTO chunk_embeddings (chunk_id, tenant_id, project_id, embedding)
        SELECT c.id, c.tenant_id, c.project_id,
               (SELECT array_agg(ce.v[d] + (random() - 0.5) * %s ORDER BY d)::vector
                FROM generate_series(1, array_length(ce.v, 1)) d)
        FROM chunks c
        JOIN centers ce ON ce.i = c.id %% %s
        WHERE c.project_id = %s
        """,
        (NOISE, N_CLUSTERS, project_id),
    )


@pytest.fixture()
def corpus(connection: psycopg.Connection, empty_database: ThrowAwayDatabase, two_tenants: SeededTenants):
    """Tenant A: 10 000 vectors in one project; tenant B: 100 vectors in one project."""
    dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
    with tenant_tx(connection, two_tenants.a):
        project_a = create_project(connection, name="A tower")
    with tenant_tx(connection, two_tenants.b):
        project_b = create_project(connection, name="B school")
    # Bulk load as the superuser (bypasses RLS): rebuild the HNSW index once instead of
    # inserting 10 000 vectors into it one by one.
    with psycopg.connect(empty_database.admin_url, autocommit=True) as admin:
        admin.execute("SELECT setseed(0.42)")
        admin.execute(
            "CREATE TEMP TABLE centers AS SELECT i, "
            "(SELECT array_agg(random() - 0.5) FROM generate_series(1, %s) WHERE i >= 0) AS v "
            "FROM generate_series(0, %s) i",
            (dim, N_CLUSTERS - 1),
        )
        centers = [row[0] for row in admin.execute("SELECT v FROM centers ORDER BY i").fetchall()]
        admin.execute(f"DROP INDEX {HNSW_INDEX}")
        _bulk_load(admin, two_tenants.a, project_a, LARGE_TENANT_VECTORS)
        _bulk_load(admin, two_tenants.b, project_b, SMALL_TENANT_VECTORS)
        # Serial build in local memory (Docker's default 64 MB /dev/shm is too small for workers).
        admin.execute("SET max_parallel_maintenance_workers = 0")
        admin.execute("SET maintenance_work_mem = '128MB'")
        admin.execute(f"CREATE INDEX {HNSW_INDEX} ON chunk_embeddings USING hnsw (embedding vector_cosine_ops)")
        admin.execute("ANALYZE")
    rng = random.Random(7)
    queries = [
        [value + (rng.random() - 0.5) * NOISE for value in centers[rng.randrange(N_CLUSTERS)]]
        for _ in range(N_QUERIES)
    ]
    assert len(queries[0]) == dim
    return {"a": (two_tenants.a, project_a), "b": (two_tenants.b, project_b), "queries": queries}


def _exact_ids(conn: psycopg.Connection, tenant: TenantContext, project_id: int, query: list[float]) -> list[int]:
    """Brute-force top-k (no index), the ground truth."""
    with tenant_tx(conn, tenant):
        conn.execute("SET LOCAL enable_indexscan = off")
        conn.execute("SET LOCAL enable_bitmapscan = off")
        rows = conn.execute(
            "SELECT chunk_id FROM chunk_embeddings WHERE project_id = %s ORDER BY embedding <=> %s::vector LIMIT %s",
            (project_id, vector_literal(query), K),
        ).fetchall()
    return [row["chunk_id"] for row in rows]


def _search(
    conn: psycopg.Connection,
    tenant: TenantContext,
    project_id: int,
    query: list[float],
    *,
    force_hnsw: bool,
) -> tuple[list[dict], str]:
    """Run search_similar_chunks; with `force_hnsw` the planner must use the global HNSW index."""
    with tenant_tx(conn, tenant, read_only=True):
        if force_hnsw:
            # Penalize the B-tree + exact sort path the planner prefers for small tenants.
            for setting in ("enable_seqscan", "enable_bitmapscan", "enable_sort"):
                conn.execute(f"SET LOCAL {setting} = off")
        rows = search_similar_chunks(conn, project_id, query, limit=K)
        plan = "\n".join(
            row["QUERY PLAN"]
            for row in conn.execute(
                "EXPLAIN (COSTS OFF) SELECT chunk_id FROM chunk_embeddings WHERE project_id = %s "
                "ORDER BY embedding <=> %s::vector LIMIT %s",
                (project_id, vector_literal(query), K),
            ).fetchall()
        )
    return rows, re.sub(r"'\[[^']*\]'", "'[...]'", plan)


def _recall(found: list[int], exact: list[int]) -> float:
    return len(set(found) & set(exact)) / len(exact)


def test_small_tenant_gets_k_results_from_the_global_hnsw_index(
    connection: psycopg.Connection, corpus: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_b, project_b = corpus["b"]
    with tenant_tx(connection, tenant_b):
        b_ids = {row["chunk_id"] for row in connection.execute("SELECT chunk_id FROM chunk_embeddings").fetchall()}
    assert len(b_ids) == SMALL_TENANT_VECTORS

    # The failure mode the settings prevent: HNSW without iterative scan, then RLS/project filter.
    monkeypatch.setattr(settings, "VECTOR_HNSW_ITERATIVE_SCAN", "off")
    without = []
    for query in corpus["queries"]:
        rows, plan = _search(connection, tenant_b, project_b, query, force_hnsw=True)
        assert HNSW_INDEX in plan
        without.append(len(rows))

    monkeypatch.setattr(settings, "VECTOR_HNSW_ITERATIVE_SCAN", "relaxed_order")
    recalls = []
    for query in corpus["queries"]:
        rows, plan = _search(connection, tenant_b, project_b, query, force_hnsw=True)
        assert HNSW_INDEX in plan
        ids = [row["id"] for row in rows]
        assert len(ids) == K
        assert set(ids) <= b_ids  # never another tenant's chunk
        distances = [row["distance"] for row in rows]
        assert distances == sorted(distances)  # re-sorted after relaxed_order
        recalls.append(_recall(ids, _exact_ids(connection, tenant_b, project_b, query)))

    mean_without = sum(without) / len(without)
    mean_recall = sum(recalls) / len(recalls)
    print(
        f"\nsmall tenant (1 %): rows/query without iterative scan = {mean_without:.2f}/{K} "
        f"(max {max(without)}); with relaxed_order = {K}/{K}, recall@{K} = {mean_recall:.3f} "
        f"(min {min(recalls):.2f})"
    )
    assert max(without) < K, "expected the post-filter recall loss without iterative scans"
    assert mean_recall >= 0.9


def test_default_planner_is_exact_for_the_small_tenant(connection: psycopg.Connection, corpus: dict) -> None:
    tenant_b, project_b = corpus["b"]
    plan = ""
    for query in corpus["queries"]:
        rows, plan = _search(connection, tenant_b, project_b, query, force_hnsw=False)
        assert [row["id"] for row in rows] == _exact_ids(connection, tenant_b, project_b, query)
    print(f"\nsmall tenant, default planner: recall@{K} = 1.000 (exact); plan:\n{plan}")


def test_large_tenant_recall_through_hnsw(connection: psycopg.Connection, corpus: dict) -> None:
    tenant_a, project_a = corpus["a"]
    recalls = []
    for query in corpus["queries"]:
        rows, plan = _search(connection, tenant_a, project_a, query, force_hnsw=False)
        assert len(rows) == K
        recalls.append(_recall([row["id"] for row in rows], _exact_ids(connection, tenant_a, project_a, query)))
    mean_recall = sum(recalls) / len(recalls)
    print(f"\nlarge tenant (99 %): recall@{K} = {mean_recall:.3f} (min {min(recalls):.2f}); plan:\n{plan}")
    assert HNSW_INDEX in plan
    assert mean_recall >= 0.9


def test_search_never_crosses_tenants_even_with_a_foreign_project_id(
    connection: psycopg.Connection, corpus: dict
) -> None:
    """A bug passing tenant B's project id in tenant A's context returns nothing (RLS)."""
    tenant_a, _project_a = corpus["a"]
    _tenant_b, project_b = corpus["b"]
    rows, _plan = _search(connection, tenant_a, project_b, corpus["queries"][0], force_hnsw=True)
    assert rows == []
