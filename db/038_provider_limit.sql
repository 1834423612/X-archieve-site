-- Existing workers keep reading and writing the same two-column cooldown table.
-- Clearing a recovered incident also resets its no-hint backoff.
CREATE TABLE provider_limit_state (
    provider text PRIMARY KEY REFERENCES provider_cooldowns(provider) ON DELETE CASCADE,
    level smallint NOT NULL CHECK (level BETWEEN 1 AND 3)
);
