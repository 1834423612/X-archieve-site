-- An anonymous denial is expected for a protected post the owner has
-- successfully archived. Keep the original observation for query eligibility.
CREATE VIEW displayed_post_issues AS
SELECT rp.post_id,rp.reason,rp.observed_at FROM remote_posts rp
WHERE rp.resolved_at IS NULL AND (
    rp.reason <> 'restricted' OR NOT EXISTS (
        SELECT 1 FROM private_fx_items i
        JOIN posts p ON p.post_id=i.post_id
        JOIN protected_authors a ON a.user_id=p.author_user_id
        WHERE i.post_id=rp.post_id AND NOT p.is_stub AND p.selected_version_id IS NOT NULL
    )
);
