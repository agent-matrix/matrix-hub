-- Optional, offline review only. Apply after the LM-016 schema.
-- A trusted import must attest the manifest hash to artifact digest mapping.
-- The Hub role has SELECT only, with no right to manufacture bindings or proofs.
CREATE TABLE lm_catalog.entity_binding (
    revision text REFERENCES lm_catalog.snapshot,
    uid text NOT NULL,
    content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    publisher text NOT NULL,
    product_id text NOT NULL,
    version text NOT NULL,
    transport text NOT NULL,
    artifact_digest text NOT NULL,
    PRIMARY KEY (uid, revision),
    FOREIGN KEY (publisher, product_id, version, transport, artifact_digest)
        REFERENCES lm_catalog.release (publisher, product_id, version, transport, artifact_digest)
);
