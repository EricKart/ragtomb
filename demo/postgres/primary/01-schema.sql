CREATE EXTENSION IF NOT EXISTS vector;

-- The source of truth. Delete / revoke / update hooks change this table only.
CREATE TABLE documents (
    doc_id     text PRIMARY KEY,
    text       text        NOT NULL,
    acl        text[]      NOT NULL DEFAULT '{}',
    version    int         NOT NULL DEFAULT 1,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- The index. Written only by sync-worker, so it lags the source.
-- No foreign key on purpose: chunks are allowed to outlive their document.
CREATE TABLE chunks (
    chunk_id    bigserial PRIMARY KEY,
    doc_id      text        NOT NULL,
    doc_version int         NOT NULL,
    ord         int         NOT NULL,
    text        text        NOT NULL,
    acl         text[]      NOT NULL,
    metadata    jsonb       NOT NULL DEFAULT '{}',
    embedding   vector(384) NOT NULL
);

CREATE INDEX chunks_doc_id_idx ON chunks (doc_id);
-- No ANN index: the corpus is tiny, and an exact scan keeps retrieval deterministic.
