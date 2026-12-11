// Kept in this tab's memory. A history entry points to its own paginated feed.
let last = null;

export function rememberFeed(endpoint, postId, extra) {
  const key = crypto.randomUUID();
  history.replaceState({ ...history.state, archiveFeed: key }, "");
  last = { key, endpoint, postId, extra, y: window.scrollY };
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
