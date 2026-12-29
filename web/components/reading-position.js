// Keep contents and opaque cursors in memory. Browser history only gets an
// opaque key. Revalidating page one never replaces a reader's active list.
const views = new Map();
const capacity = 16;
let active = null;
let sequence = 0;
let nextTab;
let destination;
const sections = new Map();

export function clearReadingHistory() {
  views.clear();
  sections.clear();
  active = nextTab = destination = null;
}

function rememberSection(href, view) {
  if (!view) return;
  sections.delete(href);
  sections.set(href, view);
  if (sections.size > 10) sections.delete(sections.keys().next().value);
}

function sectionKey(href) {
  return href === "/" ? "/?collection=all" : href;
}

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
    const tab =
      nextTab &&
      nextTab.href === window.location.pathname + window.location.search &&
      nextTab.from === active?.key
        ? nextTab
        : null;
    nextTab = null;
    const address = sectionKey(location.pathname + location.search);
    const reuse = destination === address ? sections.get(address) : null;
    destination = null;
    view = {
      key,
      previous: tab?.parent ?? active?.key,
      tabGroup: tab?.group,
      route: window.location?.pathname,
      fields: new Map(),
      resources: new Map(),
      y: reuse?.y ?? 0,
      ...(reuse
        ? {
            fields: new Map(reuse.fields),
            resources: new Map(reuse.resources),
            endpoint: reuse.endpoint,
            extra: reuse.extra,
            anchor: reuse.anchor,
          }
        : {}),
    };
    // A replaced sibling has no entry left to return to. Do not let repeated
    // tab switches evict the primary page from the bounded memory cache.
    if (tab && tab.from !== tab.parent) views.delete(tab.from);
    history.replaceState({ ...history.state, archiveView: key }, "");
  }
  views.delete(view.key);
  views.set(view.key, view);
  if (views.size > capacity) views.delete(views.keys().next().value);
  active = view;
  destination = null;
  if (location.pathname === "/" || view.tabGroup === "navigation")
    rememberSection(sectionKey(location.pathname + location.search), view);
  return view;
}

export function hasPreviousView() {
  return (
    views.has(current()?.previous) ||
    Boolean(current() && history.state?.archivePanel)
  );
}

// One depth per tab group. A detail link still pushes its own activity.
// Keep the intent in memory until Next commits that exact URL. Back and
// Forward restore the original entry, including its own filters and cursor.
export function switchTab(
  router,
  href,
  primary = false,
  group = location.pathname,
) {
  const here = location.pathname + location.search;
  const view = current();
  if (!view) return router.push(href);
  const sibling = view.tabGroup === group;
  if (sibling && primary) {
    nextTab = null;
    return router.back();
  }
  if (href === here) return;
  if (primary) return router.replace(href);
  // "/" can redirect to the most recently opened collection after a reload.
  // Preserve an explicit home address under its secondary tabs.
  if (here === "/")
    history.replaceState({ ...history.state }, "", "/?collection=all");
  nextTab = {
    group,
    href,
    from: view.key,
    parent: sibling ? view.previous : view.key,
  };
  if (sibling) router.replace(href);
  else router.push(href);
}

export function switchSection(router, href) {
  const here = sectionKey(location.pathname + location.search);
  if (location.pathname.split("/").filter(Boolean).length <= 1)
    rememberSection(here, current());
  destination = sectionKey(href);
  if (location.pathname !== "/" && current()?.tabGroup !== "navigation")
    return router.push(href);
  return switchTab(
    router,
    href,
    href.startsWith("/?collection=all"),
    "navigation",
  );
}

export function readFeed(endpoint, view = current()) {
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

export function saveFeed(endpoint, extra, marks, view = enterView()) {
  view.endpoint = endpoint;
  view.extra = markedPages(extra, marks);
}

export function rememberPostMarks(id, values) {
  for (const view of new Set([...views.values(), ...sections.values()])) {
    if (view.extra?.posts.some((p) => p.id === id))
      view.extra = markedPages(view.extra, { [id]: values });
    const update = (post) => (post?.id === id ? { ...post, ...values } : post);
    for (const resource of view.resources.values()) {
      for (const key of ["data", "pending"]) {
        const page = resource[key];
        if (page?.posts) resource[key] = markedPages(page, { [id]: values });
        if (page?.post)
          resource[key] = {
            ...page,
            post: update(page.post),
            parent: update(page.parent),
            replies: page.replies?.map(update),
          };
      }
    }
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
  for (const view of new Set([...views.values(), ...sections.values()])) {
    if (view.extra) view.extra = prunePages(view.extra, deleted);
    for (const [path, resource] of view.resources) {
      for (const key of ["data", "pending"]) {
        const page = resource[key];
        if (page?.posts) resource[key] = prunePages(page, deleted);
        // Detail payloads also contain ancestors, quoted posts and versions.
        // Discard the whole object so no deleted text can resurface on back.
        if (page?.post) view.resources.delete(path);
      }
    }
  }
}
