// Kept in this tab's memory. A history entry points to its own paginated feed.
let last = null;
let sequence = 0;

// Page one is fetched again on return. Later pages come from the snapshot, so
// apply only confirmed changes and keep distinct repost events intact.
function markedPages(extra, changes) {
  if (!extra || !changes) return extra;
  return {
    ...extra,
    posts: extra.posts.map((p) =>
      changes[p.id] ? { ...p, ...changes[p.id] } : p,
    ),
  };
}

export function rememberPostMarks(id, values) {
  if (last?.extra) last.extra = markedPages(last.extra, { [id]: values });
}

export function rememberFeed(endpoint, postId, extra, marks) {
  // Plain HTTP may lack randomUUID. This key only identifies a history entry.
  const key =
    globalThis.crypto?.randomUUID?.() ?? `feed-${Date.now()}-${++sequence}`;
  history.replaceState({ ...history.state, archiveFeed: key }, "");
  last = {
    key,
    endpoint,
    postId,
    extra: markedPages(extra, marks),
    y: window.scrollY,
  };
}

export function returnPosition(endpoint) {
  if (
    typeof window === "undefined" ||
    !last ||
    history.state?.archiveFeed !== last.key ||
    last.endpoint !== endpoint
  )
    return null;
  return last;
}

export function cameFromFeed(postId) {
  return last?.postId === postId;
}
