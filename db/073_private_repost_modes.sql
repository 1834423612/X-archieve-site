-- Existing grants and all historical cursors are originals-only. The inactive
-- mode keeps its own listing positions, never a second authorization or quota.
ALTER TABLE private_fx_runs
    ADD COLUMN include_reposts boolean NOT NULL DEFAULT false,
    ADD CHECK (NOT include_reposts OR kind='timeline');

ALTER TABLE private_fx_progress
    ADD COLUMN include_reposts boolean NOT NULL DEFAULT false,
    ADD COLUMN other_mode jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(other_mode)='object'),
    ADD CHECK (NOT include_reposts OR kind='timeline');
