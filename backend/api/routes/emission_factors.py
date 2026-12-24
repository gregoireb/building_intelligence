"""Emission-factor library API (module `carbon`, permission `carbon.manage_factors`, tenant admins).

    POST/GET          /api/v1/emission-factors/datasets
    GET/PATCH/DELETE  /api/v1/emission-factors/datasets/{dataset_id}
    POST              /api/v1/emission-factors/datasets/{dataset_id}/import    CSV, all or nothing
    GET               /api/v1/emission-factors/datasets/{dataset_id}/factors   keyset pages on id
    POST              /api/v1/emission-factors/recalculate                     every project of the tenant

The product ships no emission factor: a tenant imports the datasets it is licensed to use. A
dataset belongs to the caller's tenant (row-level security): another tenant's id answers 404 like
a missing one. Every write is audited as `carbon.manage_factors` with `details.op`.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile, status

from backend.api.authorization import AuthContext, require_permission
from backend.api.dependencies import RequestConnection, upload_rate_limit
from backend.api.pagination import PageRequest, page_params
from backend.api.schemas.carbon import (
    CarbonRecalculation,
    EmissionFactorDatasetCreate,
    EmissionFactorDatasetResponse,
    EmissionFactorDatasetUpdate,
    EmissionFactorImportResult,
    EmissionFactorResponse,
)
from backend.core.config import settings
from backend.db import emission_factors as db
from backend.db.audit import record_event
from backend.db.database import iso_timestamp
from backend.db.tenancy import tenant_tx

router = APIRouter(prefix="/api/v1/emission-factors", tags=["emission-factors"])

ManageFactors = Annotated[AuthContext, Depends(require_permission("carbon.manage_factors"))]
FactorsPage = Annotated[PageRequest, Depends(page_params("emission_factors", ("int",)))]

_NOT_FOUND = "Emission-factor dataset not found."
_URL_FIELDS = ("licence_uri", "source_uri")

# The calculation and CSV parsing live in the carbon module package, whose manifest imports this
# router: imported inside the handlers to avoid an import cycle.


def is_usable(row: dict[str, Any], today: date) -> bool:
    """Whether a dataset is used for calculations on `today` (same rule as `usable_factors`)."""
    return (
        row["status"] == "active"
        and bool(row["commercial_use_allowed"])
        and (row.get("valid_from") is None or row["valid_from"] <= today)
        and (row.get("valid_until") is None or row["valid_until"] >= today)
    )


def _to_dataset(row: dict[str, Any]) -> EmissionFactorDatasetResponse:
    from backend.modules.carbon.calculation import calculation_date

    return EmissionFactorDatasetResponse(
        id=int(row["id"]),
        name=str(row["name"]),
        publisher=row.get("publisher"),
        dataset_version=str(row["dataset_version"]),
        licence_name=str(row["licence_name"]),
        licence_uri=row.get("licence_uri"),
        source_uri=row.get("source_uri"),
        commercial_use_allowed=bool(row["commercial_use_allowed"]),
        valid_from=row.get("valid_from"),
        valid_until=row.get("valid_until"),
        notes=row.get("notes"),
        status=row["status"],
        usable=is_usable(row, calculation_date()),
        factor_count=int(row.get("factor_count") or 0),
        created_by=str(row["created_by"]) if row.get("created_by") else None,
        created_at=iso_timestamp(row["created_at"]),
        updated_at=iso_timestamp(row["updated_at"]),
    )


def _to_factor(row: dict[str, Any]) -> EmissionFactorResponse:
    return EmissionFactorResponse(
        id=int(row["id"]),
        dataset_id=int(row["dataset_id"]),
        material_key=str(row["material_key"]),
        category=row.get("category"),
        aliases=list(row.get("aliases") or []),
        declared_unit=row["declared_unit"],
        kgco2e_per_unit=float(row["kgco2e_per_unit"]),
        lifecycle_modules=str(row["lifecycle_modules"]),
        module_d_kgco2e_per_unit=row.get("module_d_kgco2e_per_unit"),
        data_quality_tier=row["data_quality_tier"],
        density_kg_m3=row.get("density_kg_m3"),
        epd_reference=row.get("epd_reference"),
        source_uri=row.get("source_uri"),
    )


def _values(payload: EmissionFactorDatasetCreate | EmissionFactorDatasetUpdate, *, exclude_unset: bool) -> dict[str, Any]:
    values = payload.model_dump(exclude_unset=exclude_unset)
    for field in _URL_FIELDS:
        if values.get(field) is not None:
            values[field] = str(values[field])
    return values


def _dataset_or_404(conn: RequestConnection, dataset_id: int) -> dict[str, Any]:
    row = db.get_dataset(conn, dataset_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    return row


def _conflict() -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A dataset with this name and version already exists.")


def _invalid(exc: Exception) -> HTTPException:
    return HTTPException(status_code=422, detail=f"Invalid dataset values ({exc}).")


# --------------------------------------------------------------------------- datasets


@router.post("/datasets", response_model=EmissionFactorDatasetResponse, status_code=status.HTTP_201_CREATED)
def create_dataset(
    payload: EmissionFactorDatasetCreate, conn: RequestConnection, auth: ManageFactors
) -> EmissionFactorDatasetResponse:
    """Declare a dataset (publisher, version, licence, validity). Factors are imported separately."""
    try:
        with tenant_tx(conn, auth.tenant):
            dataset_id = db.create_dataset(conn, _values(payload, exclude_unset=False))
            record_event(
                conn,
                "carbon.manage_factors",
                f"emission_factor_dataset:{dataset_id}",
                details={
                    "op": "create",
                    "name": payload.name,
                    "version": payload.dataset_version,
                    "commercial_use_allowed": payload.commercial_use_allowed,
                },
            )
            row = db.get_dataset(conn, dataset_id)
    except db.DuplicateDatasetError as exc:
        raise _conflict() from exc
    except db.InvalidDatasetError as exc:
        raise _invalid(exc) from exc
    return _to_dataset(row)


@router.get("/datasets", response_model=list[EmissionFactorDatasetResponse])
def list_datasets(conn: RequestConnection, auth: ManageFactors) -> list[EmissionFactorDatasetResponse]:
    """Every dataset of the tenant with its factor count and whether it is used for calculations."""
    with tenant_tx(conn, auth.tenant, read_only=True):
        return [_to_dataset(row) for row in db.list_datasets(conn)]


@router.get("/datasets/{dataset_id}", response_model=EmissionFactorDatasetResponse)
def get_dataset(dataset_id: int, conn: RequestConnection, auth: ManageFactors) -> EmissionFactorDatasetResponse:
    with tenant_tx(conn, auth.tenant, read_only=True):
        return _to_dataset(_dataset_or_404(conn, dataset_id))


@router.patch("/datasets/{dataset_id}", response_model=EmissionFactorDatasetResponse)
def update_dataset(
    dataset_id: int, payload: EmissionFactorDatasetUpdate, conn: RequestConnection, auth: ManageFactors
) -> EmissionFactorDatasetResponse:
    """Update a dataset's metadata (licence, validity, status). Existing results are kept until recalculated."""
    changes = _values(payload, exclude_unset=True)
    for required in ("name", "dataset_version", "licence_name", "commercial_use_allowed", "status"):
        if required in changes and changes[required] is None:
            raise HTTPException(status_code=422, detail=f"{required} cannot be null.")
    try:
        with tenant_tx(conn, auth.tenant):
            if not db.update_dataset(conn, dataset_id, changes):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
            record_event(
                conn,
                "carbon.manage_factors",
                f"emission_factor_dataset:{dataset_id}",
                details={"op": "update", "fields": sorted(changes)},
            )
            row = db.get_dataset(conn, dataset_id)
    except db.DuplicateDatasetError as exc:
        raise _conflict() from exc
    except db.InvalidDatasetError as exc:
        raise _invalid(exc) from exc
    return _to_dataset(row)


@router.delete("/datasets/{dataset_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_dataset(dataset_id: int, conn: RequestConnection, auth: ManageFactors) -> None:
    """Delete a dataset and its factors; carbon results computed with it go back to `pending`."""
    # Results of every project of the tenant are reset, whatever the admin's project memberships.
    with tenant_tx(conn, auth.tenant.for_job("emission_factor_dataset_delete")):
        row = _dataset_or_404(conn, dataset_id)
        reset = db.delete_dataset(conn, dataset_id)
        record_event(
            conn,
            "carbon.manage_factors",
            f"emission_factor_dataset:{dataset_id}",
            details={
                "op": "delete",
                "name": row["name"],
                "version": row["dataset_version"],
                "factors": int(row["factor_count"]),
                "carbon_rows_reset": reset or 0,
            },
        )


# --------------------------------------------------------------------------- factors


@router.post(
    "/datasets/{dataset_id}/import",
    response_model=EmissionFactorImportResult,
    dependencies=[Depends(upload_rate_limit)],
)
async def import_factors(
    dataset_id: int,
    conn: RequestConnection,
    auth: ManageFactors,
    uploaded_file: UploadFile = File(...),
    replace: Annotated[bool, Query(description="Replace the dataset's factors instead of adding to them.")] = False,
) -> EmissionFactorImportResult:
    """Import factors from a CSV file (format: docs/modules.md), validated, all or nothing."""
    from backend.modules.carbon.factor_csv import FactorCsvError, parse_factor_csv

    with tenant_tx(conn, auth.tenant, read_only=True):
        _dataset_or_404(conn, dataset_id)  # before reading: nothing is parsed for a foreign id
    filename = (uploaded_file.filename or "").lower()
    try:
        if not filename.endswith(".csv"):
            raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail="Upload a .csv file.")
        limit = settings.emission_factor_csv_max_bytes
        content = await uploaded_file.read(limit + 1)
    finally:
        await uploaded_file.close()
    if len(content) > limit:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"The CSV file exceeds {settings.EMISSION_FACTOR_CSV_MAX_MB} MB.",
        )
    try:
        rows = parse_factor_csv(content, max_rows=settings.EMISSION_FACTOR_CSV_MAX_ROWS)
    except FactorCsvError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid CSV, nothing imported. {exc}") from exc

    try:
        with tenant_tx(conn, auth.tenant):
            _dataset_or_404(conn, dataset_id)
            imported = db.insert_factors(conn, dataset_id, rows, replace=replace)
            record_event(
                conn,
                "carbon.manage_factors",
                f"emission_factor_dataset:{dataset_id}",
                details={"op": "import", "rows": imported, "replace": replace, "filename": uploaded_file.filename},
            )
            row = db.get_dataset(conn, dataset_id)
    except db.DuplicateFactorError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A factor with the same material_key, declared_unit and lifecycle_modules already exists ({exc}). "
            "Nothing imported; use replace=true to replace the dataset's factors.",
        ) from exc
    return EmissionFactorImportResult(
        dataset_id=dataset_id, imported=imported, replaced=replace, factor_count=int(row["factor_count"])
    )


@router.get("/datasets/{dataset_id}/factors", response_model=list[EmissionFactorResponse])
def list_factors(
    dataset_id: int,
    conn: RequestConnection,
    auth: ManageFactors,
    page: FactorsPage,
    request: Request,
    response: Response,
) -> list[EmissionFactorResponse]:
    """Factors of a dataset, by id (keyset pages: `limit`, `cursor`, X-Next-Cursor)."""
    with tenant_tx(conn, auth.tenant, read_only=True):
        _dataset_or_404(conn, dataset_id)
        rows = db.list_factors(conn, dataset_id, limit=page.fetch_limit, after=page.after)
    rows = page.finish(rows, lambda row: (row["id"],), request, response)
    return [_to_factor(row) for row in rows]


@router.post("/recalculate", response_model=CarbonRecalculation)
def recalculate_tenant(conn: RequestConnection, auth: ManageFactors) -> CarbonRecalculation:
    """Recompute the carbon of every project of the tenant from the stored quantities."""
    from backend.modules.carbon.calculation import recalculate_all

    with tenant_tx(conn, auth.tenant.for_job("carbon_recalculation")):
        totals = recalculate_all(conn)
        record_event(conn, "carbon.manage_factors", "emission_factors", details={"op": "recalculate", **totals})
    return CarbonRecalculation(**totals)
