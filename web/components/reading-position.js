// Keep contents and opaque cursors in memory. Browser history only gets an
// opaque key, and page one is always revalidated against the local archive.
const views = new Map();
const capacity = 16;
let active = null;
let sequence = 0;

function current() {
  return typeof window !== "undefined" && views.get(history.state?.archiveView);
}

// Called from layout effects after Next.js has committed the history entry.
// The same visit survives nested routes, back/forward and repeated URLs.
export function enterView() {
  let view = current();
  if (!view) {
    const key =
      globalThis.crypto?.randomUUID?.() ?? `view-${Date.now()}-${++sequence}`;
    view = { key, previous: active?.key, fields: new Map(), y: 0 };
    history.replaceState({ ...history.state, archiveView: key }, "");
  }
  views.delete(view.key);
  views.set(view.key, view);
  if (views.size > capacity) views.delete(views.keys().next().value);
  active = view;
  return view;
}

export function hasPreviousView() {
  return views.has(current()?.previous);
}

export function readFeed(endpoint) {
  const view = current();
  return view?.endpoint === endpoint ? view.extra : null;
}

function markedPages(extra, changes) {
  if (!extra || !changes || !Object.keys(changes).length) return extra;
  return {
    ...extra,
    posts: extra.posts.map((p) =>
      changes[p.id] ? { ...p, ...changes[p.id] } : p,
    ),
  };
}

export function saveFeed(endpoint, extra, marks) {
  const view = enterView();
  view.endpoint = endpoint;
  view.extra = markedPages(extra, marks);
}

export function rememberPostMarks(id, values) {
  for (const view of views.values()) {
    if (view.extra?.posts.some((p) => p.id === id))
      view.extra = markedPages(view.extra, { [id]: values });
  }
}

export function prunePages(extra, ids) {
  if (!extra) return extra;
  return {
    ...extra,
    posts: extra.posts
      .filter((p) => !ids.has(p.id))
      .map((p) =>
        ids.has(p.quoteId) || ids.has(p.quote?.id) ? { ...p, quote: null } : p,
      ),
  };
}

export function forgetPosts(ids) {
  const deleted = new Set(ids);
  for (const view of views.values()) {
    if (view.extra) view.extra = prunePages(view.extra, deleted);
  }
}
