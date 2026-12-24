"""Emission-factor library CLI (carbon module): import a tenant's licensed factor datasets.

The product ships no emission factor. An operator imports, for one tenant, a CSV file of a
dataset the tenant is licensed to use (format: docs/modules.md, "Emission-factor library"), then
recalculates the carbon of the tenant's projects from the stored IFC quantities.

From the repository root (or `backend/` with `PYTHONPATH=..`):

    python -m backend.emission_factors datasets acme
    python -m backend.emission_factors import acme factors.csv \\
        --name "National database" --version 2026-01 --licence "Publisher licence v2" \\
        --commercial-use --publisher "Publisher" --source-uri https://example.org/dataset
    python -m backend.emission_factors import acme more.csv --dataset-id 3 --replace --recalculate
    python -m backend.emission_factors recalculate acme [--project 42]

`import` creates the dataset when `--dataset-id` is not given (`--commercial-use` or
`--no-commercial-use` is then required: a dataset whose licence does not allow commercial use is
stored but never used for calculations). The import is validated and all or nothing. Every write
is audited in the tenant (`carbon.manage_factors`, `details.via = "cli"`). Runs with the runtime
role (`DATABASE_URL`, row-level security applies) unless `--database-url` is given.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import psycopg

from backend.core.config import settings
from backend.db import emission_factors as db
from backend.db.audit import record_event
from backend.db.database import Connection, get_connection
from backend.db.tenancy import TenantNotFoundError, tenant_context_for_slug, tenant_tx
from backend.modules.carbon.calculation import recalculate, recalculate_all
from backend.modules.carbon.factor_csv import FactorCsvError, parse_factor_csv


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m backend.emission_factors", description=__doc__.split("\n")[0])
    parser.add_argument("--database-url", default=None, help="libpq URL (default: DATABASE_URL).")
    sub = parser.add_subparsers(dest="command", required=True)

    datasets = sub.add_parser("datasets", help="List a tenant's emission-factor datasets.")
    datasets.add_argument("slug")

    imp = sub.add_parser("import", help="Import a CSV file of factors into a (new or existing) dataset.")
    imp.add_argument("slug")
    imp.add_argument("csv", type=Path)
    imp.add_argument("--dataset-id", type=int, default=None, help="Existing dataset (otherwise one is created).")
    imp.add_argument("--name")
    imp.add_argument("--version", dest="dataset_version")
    imp.add_argument("--licence", dest="licence_name")
    imp.add_argument("--commercial-use", dest="commercial_use_allowed", action=argparse.BooleanOptionalAction, default=None)
    imp.add_argument("--publisher")
    imp.add_argument("--licence-uri")
    imp.add_argument("--source-uri")
    imp.add_argument("--valid-from", type=date.fromisoformat)
    imp.add_argument("--valid-until", type=date.fromisoformat)
    imp.add_argument("--notes")
    imp.add_argument("--status", choices=db.DATASET_STATUSES, default="active")
    imp.add_argument("--replace", action="store_true", help="Replace the dataset's factors.")
    imp.add_argument("--recalculate", action="store_true", help="Recalculate every project of the tenant afterwards.")

    recalc = sub.add_parser("recalculate", help="Recalculate carbon from stored quantities.")
    recalc.add_argument("slug")
    recalc.add_argument("--project", type=int, default=None, help="One project (default: every project).")
    return parser


def _print_recalculation(totals: dict[str, int]) -> None:
    print(
        f"Recalculated: {totals['matched']} matched, {totals['no_factor']} without factor, "
        f"{totals['no_quantity']} without convertible quantity"
        + (f" ({totals['projects']} project(s))." if "projects" in totals else ".")
    )


def _import(conn: Connection, args: argparse.Namespace) -> int:
    rows = parse_factor_csv(args.csv.read_bytes(), max_rows=settings.EMISSION_FACTOR_CSV_MAX_ROWS)
    tenant = tenant_context_for_slug(conn, args.slug).for_job("emission_factor_cli")
    with tenant_tx(conn, tenant):
        if args.dataset_id is None:
            missing = [
                flag
                for flag, value in (
                    ("--name", args.name),
                    ("--version", args.dataset_version),
                    ("--licence", args.licence_name),
                    ("--commercial-use/--no-commercial-use", args.commercial_use_allowed),
                )
                if value is None
            ]
            if missing:
                raise ValueError(f"a new dataset needs {', '.join(missing)} (or give --dataset-id).")
            values = {field: getattr(args, field, None) for field in db.DATASET_FIELDS}
            dataset_id = db.create_dataset(conn, values)
            record_event(
                conn,
                "carbon.manage_factors",
                f"emission_factor_dataset:{dataset_id}",
                details={"op": "create", "name": args.name, "version": args.dataset_version, "via": "cli"},
            )
        else:
            dataset_id = args.dataset_id
            if db.get_dataset(conn, dataset_id) is None:
                raise ValueError(f"dataset {dataset_id} not found in tenant '{args.slug}'.")
        imported = db.insert_factors(conn, dataset_id, rows, replace=args.replace)
        record_event(
            conn,
            "carbon.manage_factors",
            f"emission_factor_dataset:{dataset_id}",
            details={"op": "import", "rows": imported, "replace": args.replace, "filename": args.csv.name, "via": "cli"},
        )
        totals = recalculate_all(conn) if args.recalculate else None
        if totals is not None:
            record_event(conn, "carbon.manage_factors", "emission_factors", details={"op": "recalculate", "via": "cli", **totals})
    print(f"Imported {imported} factor(s) into dataset {dataset_id} of tenant '{args.slug}'.")
    if totals is not None:
        _print_recalculation(totals)
    return 0


def _recalculate(conn: Connection, args: argparse.Namespace) -> int:
    tenant = tenant_context_for_slug(conn, args.slug).for_job("carbon_recalculation_cli")
    with tenant_tx(conn, tenant):
        if args.project is None:
            totals = recalculate_all(conn)
            resource = "emission_factors"
        else:
            totals = recalculate(conn, project_id=args.project)
            resource = f"project:{args.project}"
        record_event(conn, "carbon.manage_factors", resource, details={"op": "recalculate", "via": "cli", **totals})
    _print_recalculation(totals)
    return 0


def _datasets(conn: Connection, args: argparse.Namespace) -> int:
    from backend.api.routes.emission_factors import is_usable
    from backend.modules.carbon.calculation import calculation_date

    tenant = tenant_context_for_slug(conn, args.slug)
    today = calculation_date()
    with tenant_tx(conn, tenant, read_only=True):
        rows = db.list_datasets(conn)
    for row in rows:
        usable = "usable" if is_usable(row, today) else "not used"
        print(
            f"{row['id']:<6}{row['name']} {row['dataset_version']}  [{row['status']}, {usable}]  "
            f"licence: {row['licence_name']}  commercial use: {'yes' if row['commercial_use_allowed'] else 'no'}  "
            f"{row['factor_count']} factor(s)"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        with get_connection(args.database_url or settings.DATABASE_URL) as conn:
            if args.command == "datasets":
                return _datasets(conn, args)
            if args.command == "import":
                return _import(conn, args)
            return _recalculate(conn, args)
    except FactorCsvError as exc:
        print("ERROR invalid CSV, nothing imported:", file=sys.stderr)
        for error in exc.errors:
            print(f"  {error}", file=sys.stderr)
        return 1
    except (db.DuplicateDatasetError, db.DuplicateFactorError) as exc:
        print(f"ERROR already exists: {exc}", file=sys.stderr)
        return 1
    except (ValueError, OSError, TenantNotFoundError, psycopg.Error) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
