-- Tenant-scoped emission-factor library (carbon module).
--
-- The product ships no emission factor: each tenant imports the datasets it is licensed to use
-- (national databases, EPD registries, commercial databases under its own licence), like the
-- licensed corpora of 0014. Embodied carbon is computed by the carbon module from these factors
-- and the quantities extracted from IFC models; it is never computed by the IFC connector.
--
--   emission_factor_datasets  one dataset (publisher, version, licence, validity, status). Only
--                             `active` datasets that are valid on the calculation date and whose
--                             licence allows commercial use (`commercial_use_allowed`) are used.
--   emission_factors          factors of a dataset: material key (+ category, aliases), declared
--                             unit, kgCO2e per declared unit for `lifecycle_modules` (A1-A3 by
--                             default), module D stored apart (never added to A1-A3 totals),
--                             data-quality tier (epd_specific > generic > default), density for
--                             unit conversion, EPD reference.
--
-- carbon_reports keeps one row per IFC element with the extracted quantities (so carbon can be
-- recalculated after a factor import without re-parsing the model) and the provenance of the
-- result: factor, dataset name + version, licence, tier, declared unit and unit conversion. A row
-- without a usable factor says so (`status`), there is no fallback factor.
--
-- Existing carbon results were computed with factors that are no longer shipped: they are
-- cleared (`status = 'pending'`, quantities kept) and the carbon figures are removed from the
-- IFC chunks (metadata and text), so no derived value of the former factor table remains.

CREATE TABLE emission_factor_datasets (
    id                     BIGSERIAL PRIMARY KEY,
    tenant_id              UUID NOT NULL DEFAULT app_current_tenant() REFERENCES tenants(id),
    name                   TEXT NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 200),
    publisher              TEXT CHECK (publisher IS NULL OR length(publisher) <= 200),
    dataset_version        TEXT NOT NULL CHECK (length(btrim(dataset_version)) BETWEEN 1 AND 100),
    licence_name           TEXT NOT NULL CHECK (length(btrim(licence_name)) BETWEEN 1 AND 200),
    licence_uri            TEXT CHECK (licence_uri IS NULL OR length(licence_uri) <= 2000),
    source_uri             TEXT CHECK (source_uri IS NULL OR length(source_uri) <= 2000),
    -- Stated by the tenant admin from the licence terms; false: never used for calculations.
    commercial_use_allowed BOOLEAN NOT NULL,
    valid_from             DATE,
    valid_until            DATE,
    notes                  TEXT CHECK (notes IS NULL OR length(notes) <= 4000),
    status                 TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('draft', 'active', 'retired')),
    created_by             UUID DEFAULT app_current_user() REFERENCES users(id) ON DELETE SET NULL,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT emission_factor_datasets_validity_chk
        CHECK (valid_from IS NULL OR valid_until IS NULL OR valid_until >= valid_from),
    CONSTRAINT emission_factor_datasets_tenant_id_id_key UNIQUE (tenant_id, id)
);
CREATE UNIQUE INDEX idx_emission_factor_datasets_tenant_name_version
    ON emission_factor_datasets (tenant_id, lower(btrim(name)), lower(btrim(dataset_version)));

CREATE TABLE emission_factors (
    id                       BIGSERIAL PRIMARY KEY,
    tenant_id                UUID NOT NULL DEFAULT app_current_tenant() REFERENCES tenants(id),
    dataset_id               BIGINT NOT NULL,
    material_key             TEXT NOT NULL CHECK (length(btrim(material_key)) BETWEEN 1 AND 200),
    category                 TEXT CHECK (category IS NULL OR length(category) <= 200),
    aliases                  TEXT[] NOT NULL DEFAULT '{}' CHECK (cardinality(aliases) <= 50),
    declared_unit            TEXT NOT NULL CHECK (declared_unit IN ('kg', 't', 'm3', 'm2', 'm', 'piece')),
    -- finite values only (NaN and infinities sort above 'Infinity' / below '-Infinity')
    kgco2e_per_unit          DOUBLE PRECISION NOT NULL
                             CHECK (kgco2e_per_unit > '-Infinity' AND kgco2e_per_unit < 'Infinity'),
    lifecycle_modules        TEXT NOT NULL DEFAULT 'A1-A3' CHECK (length(btrim(lifecycle_modules)) BETWEEN 1 AND 50),
    module_d_kgco2e_per_unit DOUBLE PRECISION
                             CHECK (module_d_kgco2e_per_unit IS NULL
                                    OR (module_d_kgco2e_per_unit > '-Infinity' AND module_d_kgco2e_per_unit < 'Infinity')),
    data_quality_tier        TEXT NOT NULL CHECK (data_quality_tier IN ('epd_specific', 'generic', 'default')),
    density_kg_m3            DOUBLE PRECISION CHECK (density_kg_m3 IS NULL OR (density_kg_m3 > 0 AND density_kg_m3 < 'Infinity')),
    epd_reference            TEXT CHECK (epd_reference IS NULL OR length(epd_reference) <= 500),
    source_uri               TEXT CHECK (source_uri IS NULL OR length(source_uri) <= 2000),
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT emission_factors_tenant_id_id_key UNIQUE (tenant_id, id),
    CONSTRAINT emission_factors_dataset_fkey
        FOREIGN KEY (tenant_id, dataset_id) REFERENCES emission_factor_datasets (tenant_id, id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX idx_emission_factors_dataset_key
    ON emission_factors (tenant_id, dataset_id, lower(btrim(material_key)), declared_unit, lifecycle_modules);

-- --------------------------------------------------------------------------- carbon_reports

ALTER TABLE carbon_reports
    ALTER COLUMN volume_m3 DROP NOT NULL,
    ALTER COLUMN carbon_kgco2e DROP NOT NULL,
    ALTER COLUMN factor_source DROP NOT NULL,
    -- quantities extracted from the model (recalculation needs no re-parsing)
    ADD COLUMN element_guid           TEXT,
    ADD COLUMN ifc_type               TEXT,
    ADD COLUMN area_m2                DOUBLE PRECISION,
    ADD COLUMN length_m               DOUBLE PRECISION,
    ADD COLUMN mass_kg                DOUBLE PRECISION,
    ADD COLUMN density_kg_m3          DOUBLE PRECISION,
    -- calculation result and provenance
    ADD COLUMN status                 TEXT NOT NULL DEFAULT 'pending'
                                      CHECK (status IN ('pending', 'matched', 'no_factor', 'no_quantity')),
    ADD COLUMN factor_id              BIGINT,
    ADD COLUMN dataset_id             BIGINT,
    ADD COLUMN dataset_name           TEXT,
    ADD COLUMN dataset_version        TEXT,
    ADD COLUMN licence_name           TEXT,
    ADD COLUMN data_quality_tier      TEXT,
    ADD COLUMN lifecycle_modules      TEXT,
    ADD COLUMN declared_unit          TEXT,
    ADD COLUMN factor_kgco2e_per_unit DOUBLE PRECISION,
    ADD COLUMN quantity_declared      DOUBLE PRECISION,
    ADD COLUMN unit_conversion        TEXT,
    ADD COLUMN module_d_kgco2e        DOUBLE PRECISION,
    ADD COLUMN calculation_note       TEXT,
    ADD COLUMN calculated_at          TIMESTAMPTZ,
    ADD CONSTRAINT carbon_reports_factor_fkey
        FOREIGN KEY (tenant_id, factor_id) REFERENCES emission_factors (tenant_id, id) ON DELETE SET NULL (factor_id),
    ADD CONSTRAINT carbon_reports_dataset_fkey
        FOREIGN KEY (tenant_id, dataset_id) REFERENCES emission_factor_datasets (tenant_id, id) ON DELETE SET NULL (dataset_id);
CREATE INDEX idx_carbon_reports_tenant_dataset ON carbon_reports (tenant_id, dataset_id);
CREATE INDEX idx_carbon_reports_tenant_factor ON carbon_reports (tenant_id, factor_id);

-- --------------------------------------------------------------------------- row-level security
-- Same treatment as every tenant-owned table since 0015: forced RLS with `tenant_isolation`, the
-- `ops_break_glass` policy and the bi_ops grants (catalog test in
-- tests/integration/test_row_level_security.py). No project_id: no `project_access` policy.

DO $$
DECLARE
    t text;
    ops_exists BOOLEAN := to_regrole('bi_ops') IS NOT NULL;
BEGIN
    FOREACH t IN ARRAY ARRAY['emission_factor_datasets', 'emission_factors']
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I '
            'USING (tenant_id = app_current_tenant()) '
            'WITH CHECK (tenant_id = app_current_tenant())',
            t);
        EXECUTE format(
            'CREATE POLICY ops_break_glass ON %I '
            'USING ((SELECT app_break_glass_active())) '
            'WITH CHECK ((SELECT app_break_glass_active()))',
            t);
        IF ops_exists THEN
            EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I TO bi_ops', t);
        END IF;
    END LOOP;
END $$;

-- --------------------------------------------------------------------------- former results
-- carbon_reports and chunks are RLS-forced for the owner too: set the tenant (and declare that
-- every project is visible, migration 0015) for each tenant in turn.

DO $$
DECLARE
    v_tenant UUID;
BEGIN
    FOR v_tenant IN SELECT t.id FROM tenants t ORDER BY t.slug LOOP
        PERFORM set_config('app.tenant_id', v_tenant::TEXT, true);
        PERFORM set_config('app.all_projects_reason', 'migration:0018_emission_factors', true);
        UPDATE carbon_reports
        SET carbon_kgco2e = NULL,
            factor_source = NULL,
            status = 'pending',
            calculation_note = 'Former built-in factors removed: import an emission-factor dataset and recalculate.';
        UPDATE chunks
        SET metadata = metadata - 'carbon_kgco2e',
            text = regexp_replace(text, ' Estimated embodied carbon \(A1-A3\): -?[0-9.]+ kgCO2e\.', '')
        WHERE source_type = 'ifc'
          AND (metadata ? 'carbon_kgco2e' OR text LIKE '%Estimated embodied carbon (A1-A3)%');
    END LOOP;
    PERFORM set_config('app.tenant_id', '', true);
    PERFORM set_config('app.all_projects_reason', '', true);
END $$;

-- A carbon figure exists exactly when a factor matched (added once the former results are cleared).
ALTER TABLE carbon_reports
    ADD CONSTRAINT carbon_reports_result_chk CHECK ((status = 'matched') = (carbon_kgco2e IS NOT NULL));
