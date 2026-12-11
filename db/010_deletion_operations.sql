CREATE TABLE deletion_operations (
    operation_id uuid PRIMARY KEY,
    post_ids text[] NOT NULL,
    shared_objects integer NOT NULL,
    reclaimable_objects integer NOT NULL,
    reclaimable_bytes bigint NOT NULL,
    cleanup_jobs bigint[] NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
