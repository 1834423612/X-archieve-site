CREATE TABLE source_records (
    response_id bigint NOT NULL, ordinal integer NOT NULL,
    post_id text NOT NULL REFERENCES posts, provider text NOT NULL,
    body jsonb NOT NULL, sha256 text NOT NULL,
    PRIMARY KEY(response_id,ordinal),
    FOREIGN KEY(response_id,ordinal) REFERENCES captured_items(response_id,ordinal) ON DELETE CASCADE
);
CREATE INDEX source_records_post ON source_records(post_id);

