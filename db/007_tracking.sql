ALTER TABLE targets ADD COLUMN user_id text;
ALTER TABLE targets ADD COLUMN head_ids text[] NOT NULL DEFAULT '{}';
