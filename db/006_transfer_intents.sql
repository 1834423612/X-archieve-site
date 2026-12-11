CREATE TABLE archive_identity (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    identity uuid NOT NULL DEFAULT gen_random_uuid()
);
INSERT INTO archive_identity(singleton) VALUES (true);
