// Keep contents and opaque cursors in memory. Browser history only gets an
// opaque key. Revalidating page one never replaces a reader's active list.
import { menuSection } from "./reader-routes.js";

const views = new Map();
const capacity = 16;
let active = null;
let sequence = 0;
let nextTab;
let destination;
const sections = new Map();

// Next reflects native history updates in a transition. On a slow phone a
// quick Back can collapse two transitions into the original URL. Notify the
// reader as soon as the view and its in-memory preview are both ready.
const navigationListeners = new Set();

export function observeActivity(listener) {
  navigationListeners.add(listener);
  window.addEventListener("popstate", listener);
  return () => {
    navigationListeners.delete(listener);
    window.removeEventListener("popstate", listener);
  };
}

export function localActivity() {
  const entry = history.state;
  return entry?.archivePost || entry?.archiveProfile || entry?.archiveSection
    ? location.pathname + location.search
    : "";
}

function publishActivity() {
  for (const listener of navigationListeners) listener();
}

export function clearReadingHistory() {
  views.clear();
  sections.clear();
  active = nextTab = destination = null;
}

// A profile may still be warm in the page behind the queue. Drop only its
// freshness timestamp, retaining the visible data, scroll anchor and pages.
export function invalidateProfile(uid) {
  if (!uid) return;
  for (const view of new Set([...views.values(), ...sections.values()])) {
    const record = view.resources.get("/accounts/" + uid);
    if (record) record.checked = 0;
    const directory = view.resources.get("/accounts");
    if (directory) directory.checked = 0;
  }
}

// A denied profile must not be recoverable by switching to a cached tab.
// Drop that profile's list pages too, without touching unrelated positions.
export function forgetProfile(path, uid) {
  for (const view of new Set([...views.values(), ...sections.values()])) {
    for (const [key, resource] of view.resources) {
      if (key === path || (uid && resource.data?.account?.id === uid)) {
        view.resources.delete(key);
      } else if (uid && key.startsWith("/feed?") &&
                 new URLSearchParams(key.slice(6)).get("owner") === String(uid)) {
        view.resources.delete(key);
        if (view.endpoint === key) view.extra = null;
      }
    }
  }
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

function newKey() {
  return (
    globalThis.crypto?.randomUUID?.() ?? `view-${Date.now()}-${++sequence}`
  );
}

// Called from layout effects after Next.js has committed the history entry.
// The same visit survives nested routes, back/forward and repeated URLs.
export function enterView() {
  let view = current();
  if (!view) {
    const key = newKey();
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
      homeDepth: tab?.homeDepth,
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
    if (tab && !tab.keepBase && tab.from !== tab.parent) views.delete(tab.from);
    history.replaceState({ ...history.state, archiveView: key }, "");
  }
  views.delete(view.key);
  views.set(view.key, view);
  if (views.size > capacity) views.delete(views.keys().next().value);
  active = view;
  destination = null;
  // A direct visit to the queue can also leave via a task's author or post
  // link, without first calling switchSection to save its position.
  if (location.pathname === "/" || location.pathname === "/crawl" || view.tabGroup === "navigation")
    rememberSection(sectionKey(location.pathname + location.search), view);
  return view;
}

export function hasPreviousView() {
  return (
    views.has(current()?.previous) ||
    Boolean(current() && history.state?.archivePanel)
  );
}

export function openProfile(event, href) {
  // Fixed numeric profile links need no server-rendered props. Only the
  // URL goes into history; the header and timeline still check the viewer.
  if (!current() || !/^\/authors\/[1-9]\d{0,31}$/.test(href) ||
      location.pathname + location.search === href || location.hash.startsWith("#media-")) return;
  event.preventDefault();
  history.pushState({ archiveProfile: true }, "", href);
  enterView();
  publishActivity();
}

// A card has already been authorized and rendered in this reader session.
// Only an opaque entry key goes into history. The thread is fetched lazily
// and the event-specific snapshot expires with this bounded view cache.
export const threadFreshMs = 10000;

export function openPost(path, post, quote, hash = "", preceding) {
  const href = path + hash;
  if (!/^\/posts\/[1-9]\d{0,31}(?:\?eventId=[1-9]\d{0,18})?$/.test(path) ||
      location.pathname + location.search === path) return false;
  const prior = [...views.values()].reverse().find((view) => view.resources.has(path));
  const previous = prior?.resources.get(path);
  const usable = previous?.data?.post?.id === post.id && !previous.notice &&
    !previous.error && Date.now() - previous.checked < threadFreshMs;
  history.pushState({ archivePost: true }, "", href);
  const view = enterView();
  view.resources.set(path, usable
    ? { ...previous, replyPages: null, opened: true }
    : { generation: 0, preview: {
      post, quote,
      ...(preceding?.unavailable
        ? { parent: null, parentUnavailable: preceding.unavailable }
        : preceding && { parent: preceding }),
    } });
  publishActivity();
  return true;
}

// Revoke every cached copy, including a repost URL for the same original.
export function forgetThread(path) {
  const post = path.split("?")[0];
  for (const view of new Set([...views.values(), ...sections.values()])) {
    for (const key of view.resources.keys()) {
      if (key.split("?")[0] === post) view.resources.delete(key);
    }
  }
}

// The sticky bar's bounding rect stops moving once the header has collapsed.
// Its preceding profile region still gives the real start of the tab strip.
export function profileStart() {
  const tabs = document.querySelector("#reading [data-profile-tabs]");
  const region = tabs?.previousElementSibling;
  if (!region) return 0;
  const top = parseFloat(getComputedStyle(tabs).top) || 0;
  return Math.max(
    0,
    Math.ceil(window.scrollY + region.getBoundingClientRect().bottom - top),
  );
}

// A profile is one activity. Its five lists have independent cursors, notices,
// media positions and scroll depth, but only one secondary history entry.
export function switchProfileTab(router, href, primary, fromPrimary) {
  const view = current();
  const route = location.pathname;
  if (!view || view.route !== route || !href.startsWith(route + "?"))
    return switchTab(router, href, primary);
  const sibling = view.tabGroup === route;
  view.y = window.scrollY;
  if (sibling && primary) return router.back();
  const root = (view.profileRoot ??= view.key);
  view.profileHref ??= route + location.search;
  const cached = [...views.values()].find(
    (item) => item.profileRoot === root && item.profileHref === href,
  );
  const target = cached ?? {
    key: newKey(),
    route,
    profileRoot: root,
    profileHref: href,
    fields: new Map(),
    resources: new Map(),
    y: Math.min(view.y, profileStart()),
  };
  for (const [path, resource] of view.resources) {
    if (path.startsWith("/accounts")) target.resources.set(path, resource);
  }
  const push = fromPrimary && !sibling;
  target.previous = push ? view.key : view.previous;
  target.tabGroup = !primary && (sibling || push) ? route : undefined;
  views.set(target.key, target);
  // Next.js reflects native history changes in useSearchParams without a
  // server-component request or its default page-level scroll behavior.
  history[push ? "pushState" : "replaceState"](
    { archiveView: target.key, ...(history.state?.archiveProfile && { archiveProfile: true }) },
    "",
    href,
  );
  enterView();
  publishActivity();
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
  const view = current();
  if (location.pathname.split("/").filter(Boolean).length <= 1)
    rememberSection(here, view);
  destination = sectionKey(href);
  if (menuSection(href) === null || !view || !history.pushState)
    return router.push(href);

  // A panel pushes one extra entry without changing the URL. Replacing
  // that entry with another section leaves its base in the stack. Keep the
  // distance to the *known* home view across sibling switches, never guess
  // that a single Back from a filter, deep link or restored tab means Home.
  const sibling = view.tabGroup === "navigation";
  const depth = (view.homeDepth ?? 1) + (history.state?.archivePanel ? 1 : 0);
  const home = href === "/?collection=all";
  if (sibling && home && views.get(view.previous)?.route === "/" && depth < history.length)
    return history.go(-depth);

  const group = !home && (location.pathname === "/" || sibling);
  if (location.pathname + location.search === "/")
    history.replaceState({ ...history.state }, "", "/?collection=all");
  nextTab = group ? {
    group: "navigation",
    href,
    from: view.key,
    parent: sibling ? view.previous : view.key,
    homeDepth: sibling ? depth : 1,
    keepBase: Boolean(history.state?.archivePanel),
  } : null;
  // Next updates its URL hooks via native history. Never copy the queue
  // panel key or the old route's Next history state into a new entry.
  history[sibling ? "replaceState" : "pushState"]({ archiveSection: true }, "", href);
  enterView();
  publishActivity();
}

export function readFeed(endpoint, view = current()) {
  return view?.endpoint === endpoint ? view.extra : null;
}

function markedPages(extra, changes) {
  if (!extra || !changes || !Object.keys(changes).length) return extra;
  return {
    ...extra,
    ...(extra.parents && { parents: Object.fromEntries(Object.entries(extra.parents).map(
      ([id, p]) => [id, changes[id] && !p.unavailable ? { ...p, ...changes[id] } : p],
    )) }),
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
    if (view.extra?.parents?.[id] || view.extra?.posts.some((p) => p.id === id))
      view.extra = markedPages(view.extra, { [id]: values });
    const update = (post) => (post?.id === id ? { ...post, ...values } : post);
    for (const resource of view.resources.values()) {
      if (resource.replyPages) {
        for (const group of ["normal", "folded"]) {
          const extra = resource.replyPages[group];
          if (extra) resource.replyPages[group] = markedPages(extra, { [id]: values });
        }
      }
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
  function withoutRemovedLinks(p) {
    if (ids.has(p.quoteId) || ids.has(p.quote?.id)) p = { ...p, quote: null };
    if (ids.has(p.replyTo)) p = { ...p, parentAuthor: null };
    return p;
  }
  return {
    ...extra,
    ...(extra.parents && { parents: Object.fromEntries(Object.entries(extra.parents)
      .filter(([id]) => !ids.has(id))
      .map(([id, p]) => [id, withoutRemovedLinks(p)])) }),
    posts: extra.posts.filter((p) => !ids.has(p.id)).map(withoutRemovedLinks),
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
        if (page?.post || resource.preview) view.resources.delete(path);
      }
    }
  }
}
