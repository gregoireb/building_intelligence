-- Content hash of uploaded files (answer provenance bundles, ticket #86).
--
-- `sha256` is the hex SHA-256 of the stored file bytes, computed while the upload is streamed.
-- It lets an inspector prove which exact document version an AI answer was based on. Rows stored
-- before this migration keep NULL; the provenance bundle then hashes the stored file on export
-- and says so. Column-level: the existing table grants and RLS policies of `files` apply.

ALTER TABLE files ADD COLUMN sha256 TEXT;
ALTER TABLE files ADD CONSTRAINT files_sha256_hex_chk CHECK (sha256 IS NULL OR sha256 ~ '^[0-9a-f]{64}$');
