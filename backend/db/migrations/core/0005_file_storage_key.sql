-- Tenant-scoped file storage (ADR 0001, implementation plan step 9).
--
-- `storage_key` is the path of the stored file relative to STORAGE_ROOT:
--     tenants/<tenant uuid>/projects/<project id>/files/<file id>_<sanitized name>
-- It replaces the absolute `file_path`, which is kept read-only for one release so that
-- `python -m backend.db.relocate_files` can move files stored with the former layout
-- (data/projects/<project id>/files/<name>). New rows leave `file_path` NULL.

ALTER TABLE files ADD COLUMN storage_key TEXT;
ALTER TABLE files ALTER COLUMN file_path DROP NOT NULL;
ALTER TABLE files ADD CONSTRAINT files_storage_key_relative_chk CHECK (
    storage_key IS NULL
    -- bound to the row's own tenant and project, no "." / ".." segments
    OR (left(storage_key, length('tenants/' || tenant_id::text || '/projects/' || project_id::text || '/files/'))
            = 'tenants/' || tenant_id::text || '/projects/' || project_id::text || '/files/'
        AND storage_key !~ '(^|/)\.\.?(/|$)')
);
ALTER TABLE files ADD CONSTRAINT files_location_chk CHECK (storage_key IS NOT NULL OR file_path IS NOT NULL);
