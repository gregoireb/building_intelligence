"""Tenant-scoped emission-factor library (migration core/0018, carbon module).

A tenant imports the emission-factor datasets it is licensed to use; the product ships none.
`emission_factor_datasets` holds a dataset's publisher, version, licence, validity and status;
`emission_factors` its factors. Only datasets that are `active`, valid on the calculation date
and whose licence allows commercial use are used for calculations (`usable_factors`).

Every helper reads or writes tenant-owned tables with forced row-level security: call them inside
`backend.db.tenancy.tenant_tx`.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

import psycopg

from backend.db.database import Connection
from backend.db.keyset import keyset_condition, limit_clause

DATASET_STATUSES = ("draft", "active", "retired")
DECLARED_UNITS = ("kg", "t", "m3", "m2", "m", "piece")
DATA_QUALITY_TIERS = ("epd_specific", "generic", "default")  # strongest first
DEFAULT_LIFECYCLE_MODULES = "A1-A3"

DATASET_FIELDS = (
    "name",
    "publisher",
    "dataset_version",
    "licence_name",
    "licence_uri",
    "source_uri",
    "commercial_use_allowed",
    "valid_from",
    "valid_until",
    "notes",
    "status",
)
FACTOR_FIELDS = (
    "material_key",
    "category",
    "aliases",
    "declared_unit",
    "kgco2e_per_unit",
    "lifecycle_modules",
    "module_d_kgco2e_per_unit",
    "data_quality_tier",
    "density_kg_m3",
    "epd_reference",
    "source_uri",
)

_DATASET_COLUMNS = """
    d.id, d.name, d.publisher, d.dataset_version, d.licence_name, d.licence_uri, d.source_uri,
    d.commercial_use_allowed, d.valid_from, d.valid_until, d.notes, d.status, d.created_by,
    d.created_at, d.updated_at,
    (SELECT count(*) FROM emission_factors f WHERE f.tenant_id = d.tenant_id AND f.dataset_id = d.id) AS factor_count
"""


class DuplicateDatasetError(ValueError):
    """Another dataset of the tenant has the same name and version (case-insensitive)."""


class DuplicateFactorError(ValueError):
    """A factor with the same material key, declared unit and lifecycle modules already exists."""


class InvalidDatasetError(ValueError):
    """The dataset values violate a database constraint (e.g. valid_until before valid_from)."""


# --------------------------------------------------------------------------- datasets


def _dataset_write(conn: Connection, query: str, params: dict[str, Any]) -> Any:
    try:
        with conn.transaction():
            return conn.execute(query, params)
    except psycopg.errors.UniqueViolation as exc:
        raise DuplicateDatasetError(params.get("name")) from exc
    except psycopg.errors.CheckViolation as exc:
        raise InvalidDatasetError(exc.diag.constraint_name or "constraint") from exc


def create_dataset(conn: Connection, values: dict[str, Any]) -> int:
    """Insert one dataset of the current tenant; returns its id."""
    columns = [column for column in DATASET_FIELDS if column in values and values[column] is not None]
    placeholders = ", ".join(f"%({column})s" for column in columns)
    cursor = _dataset_write(
        conn,
        f"INSERT INTO emission_factor_datasets ({', '.join(columns)}) VALUES ({placeholders}) RETURNING id",  # noqa: S608
        {column: values[column] for column in columns},
    )
    return int(cursor.fetchone()["id"])


def update_dataset(conn: Connection, dataset_id: int, changes: dict[str, Any]) -> bool:
    """Update the metadata of one dataset; False when it does not exist."""
    columns = [column for column in DATASET_FIELDS if column in changes]
    if not columns:
        return get_dataset(conn, dataset_id) is not None
    assignments = ", ".join(f"{column} = %({column})s" for column in columns)
    params = {column: changes[column] for column in columns} | {"dataset_id": dataset_id}
    cursor = _dataset_write(
        conn,
        f"UPDATE emission_factor_datasets SET {assignments}, updated_at = now() WHERE id = %(dataset_id)s",  # noqa: S608
        params,
    )
    return bool(cursor.rowcount)


def get_dataset(conn: Connection, dataset_id: int) -> dict[str, Any] | None:
    """One dataset of the current tenant with its factor count, or None."""
    return conn.execute(
        f"SELECT {_DATASET_COLUMNS} FROM emission_factor_datasets d WHERE d.id = %s",  # noqa: S608
        (dataset_id,),
    ).fetchone()


def find_dataset(conn: Connection, name: str, dataset_version: str) -> dict[str, Any] | None:
    """The dataset with this name and version (case-insensitive), or None."""
    return conn.execute(
        f"SELECT {_DATASET_COLUMNS} FROM emission_factor_datasets d "  # noqa: S608
        "WHERE lower(btrim(d.name)) = lower(btrim(%s)) AND lower(btrim(d.dataset_version)) = lower(btrim(%s))",
        (name, dataset_version),
    ).fetchone()


def list_datasets(conn: Connection) -> list[dict[str, Any]]:
    """Every dataset of the current tenant, by name then version."""
    return conn.execute(
        f"SELECT {_DATASET_COLUMNS} FROM emission_factor_datasets d "  # noqa: S608
        "ORDER BY lower(d.name), lower(d.dataset_version), d.id"
    ).fetchall()


def delete_dataset(conn: Connection, dataset_id: int) -> int | None:
    """Delete one dataset and its factors; None when it does not exist.

    Carbon results computed with it are reset to `pending` (no figure, no provenance) so no
    result keeps pointing at a dataset that is gone; returns how many rows were reset. Run it in a
    transaction that sees every project of the tenant (tenant admin, or a declared job).
    """
    if get_dataset(conn, dataset_id) is None:
        return None
    reset = reset_carbon_results(conn, "dataset_id = %s", (dataset_id,), "Emission-factor dataset deleted: recalculate.")
    conn.execute("DELETE FROM emission_factor_datasets WHERE id = %s", (dataset_id,))
    return reset


# --------------------------------------------------------------------------- factors


def insert_factors(conn: Connection, dataset_id: int, rows: Sequence[dict[str, Any]], *, replace: bool = False) -> int:
    """Insert validated factor rows into a dataset, all or nothing; returns the row count.

    `replace`: delete the dataset's current factors first (same transaction). Carbon results that
    used a removed factor keep their snapshot (dataset, version, value) until recalculated.
    """
    columns = ", ".join(("dataset_id", *FACTOR_FIELDS))
    placeholders = ", ".join(["%s"] * (len(FACTOR_FIELDS) + 1))
    try:
        with conn.transaction():
            if replace:
                conn.execute("DELETE FROM emission_factors WHERE dataset_id = %s", (dataset_id,))
            with conn.cursor() as cursor:
                cursor.executemany(
                    f"INSERT INTO emission_factors ({columns}) VALUES ({placeholders})",  # noqa: S608
                    [(dataset_id, *(row.get(field) for field in FACTOR_FIELDS)) for row in rows],
                )
    except psycopg.errors.UniqueViolation as exc:
        raise DuplicateFactorError(exc.diag.message_detail or "duplicate factor") from exc
    return len(rows)


def list_factors(
    conn: Connection,
    dataset_id: int,
    *,
    limit: int | None = None,
    after: Sequence[Any] | None = None,
) -> list[dict[str, Any]]:
    """Factors of one dataset in id order (keyset page on `id`)."""
    keyset, keyset_params = keyset_condition(("id",), after, descending=False)
    limit_sql, limit_params = limit_clause(limit)
    return conn.execute(
        f"""
        SELECT id, dataset_id, {", ".join(FACTOR_FIELDS)}, created_at
        FROM emission_factors
        WHERE dataset_id = %s AND {keyset}
        ORDER BY id ASC
        {limit_sql}
        """,  # noqa: S608
        [dataset_id, *keyset_params, *limit_params],
    ).fetchall()


def usable_factors(conn: Connection, on_date: date) -> list[dict[str, Any]]:
    """A1-A3 factors usable for a calculation on `on_date`.

    Only datasets that are `active`, whose licence allows commercial use, and that are valid on
    the date (`valid_from` / `valid_until`, inclusive, NULL: unbounded).
    """
    return conn.execute(
        """
        SELECT f.id, f.dataset_id, f.material_key, f.category, f.aliases, f.declared_unit,
               f.kgco2e_per_unit, f.lifecycle_modules, f.module_d_kgco2e_per_unit,
               f.data_quality_tier, f.density_kg_m3, f.epd_reference,
               d.name AS dataset_name, d.dataset_version, d.licence_name, d.publisher
        FROM emission_factors f
        JOIN emission_factor_datasets d ON d.tenant_id = f.tenant_id AND d.id = f.dataset_id
        WHERE d.status = 'active'
          AND d.commercial_use_allowed
          AND (d.valid_from IS NULL OR d.valid_from <= %(on)s)
          AND (d.valid_until IS NULL OR d.valid_until >= %(on)s)
          AND f.lifecycle_modules = %(modules)s
        ORDER BY f.id
        """,
        {"on": on_date, "modules": DEFAULT_LIFECYCLE_MODULES},
    ).fetchall()


# --------------------------------------------------------------------------- carbon results

_RESULT_COLUMNS = (
    "status",
    "carbon_kgco2e",
    "factor_source",
    "factor_id",
    "dataset_id",
    "dataset_name",
    "dataset_version",
    "licence_name",
    "data_quality_tier",
    "lifecycle_modules",
    "declared_unit",
    "factor_kgco2e_per_unit",
    "quantity_declared",
    "unit_conversion",
    "module_d_kgco2e",
    "calculation_note",
)


def save_carbon_result(conn: Connection, report_id: int, result: dict[str, Any]) -> None:
    """Store the calculation result of one carbon report row (every result column is written)."""
    assignments = ", ".join(f"{column} = %({column})s" for column in _RESULT_COLUMNS)
    params = {column: result.get(column) for column in _RESULT_COLUMNS} | {"report_id": report_id}
    conn.execute(
        f"UPDATE carbon_reports SET {assignments}, calculated_at = now() WHERE id = %(report_id)s",  # noqa: S608
        params,
    )


def reset_carbon_results(conn: Connection, where: str, params: Sequence[Any], note: str) -> int:
    """Clear the result of the carbon rows matching `where` (status `pending`); returns the count."""
    clear = ", ".join(f"{column} = NULL" for column in _RESULT_COLUMNS if column not in {"status", "calculation_note"})
    return conn.execute(
        f"UPDATE carbon_reports SET status = 'pending', {clear}, calculation_note = %s, calculated_at = now() "  # noqa: S608
        f"WHERE {where}",
        [note, *params],
    ).rowcount


def carbon_quantity_rows(conn: Connection, project_id: int | None = None, report_ids: Sequence[int] | None = None) -> list[dict[str, Any]]:
    """Quantities of the carbon rows of one project (or of the given ids), in id order."""
    conditions, params = [], []
    if project_id is not None:
        conditions.append("project_id = %s")
        params.append(project_id)
    if report_ids is not None:
        conditions.append("id = ANY(%s)")
        params.append(list(report_ids))
    where = " AND ".join(conditions) or "TRUE"
    return conn.execute(
        "SELECT id, project_id, material, volume_m3, area_m2, length_m, mass_kg, density_kg_m3 "
        f"FROM carbon_reports WHERE {where} ORDER BY id",  # noqa: S608
        params,
    ).fetchall()


def projects_with_carbon_rows(conn: Connection) -> list[int]:
    """Ids of the projects that have carbon rows (visible in the transaction)."""
    rows = conn.execute("SELECT DISTINCT project_id FROM carbon_reports ORDER BY project_id").fetchall()
    return [int(row["project_id"]) for row in rows]
