-- AI provenance metadata on assistant messages (EU AI Act Art. 50).
-- Previously an additive ALTER in `init_db()`; IF NOT EXISTS keeps it adoptable by databases
-- that already have the column.

ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS provenance JSONB;
