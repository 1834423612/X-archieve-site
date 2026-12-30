"use client";

import { useLayoutEffect, useRef, useState } from "react";
import { api } from "./client";
import { enterView, forgetProfile, forgetThread, threadFreshMs } from "./reading-position";

// The archive sorts events, so a repost and its original are distinct rows.
function rows(data) {
  return data?.posts ?? data?.replies ?? data?.accounts;
}

function identity(item) {
  return item.eventId || item.id || item.handle;
}

function changes(current, next) {
  const before = rows(current);
  const after = rows(next);
  if (!before || !after) return;
  if (before === current.replies && next.replyTotal > current.replyTotal)
    return { label: "显示 " + (next.replyTotal - current.replyTotal) + " 条回复", authors: [] };
  const known = new Set(before.map(identity));
  const added = after.filter((item) => !known.has(identity(item)));
  if (
    !added.length &&
    before.length === after.length &&
    before.every((item, i) => identity(item) === identity(after[i]))
  )
    return;
  const authors = new Map();
  for (const item of added) {
    const author = item.author || (next.accounts && item);
    if (author) authors.set(identity(author), author);
    if (authors.size === 3) break;
  }
  const unit = next.posts ? "条帖子" : next.accounts ? "位作者" : "条回复";
  return {
    label: added.length
      ? "显示 " +
        added.length +
        (added.length === after.length && next.nextCursor ? "+" : "") +
        " " +
        unit
      : "查看最新内容",
    authors: [...authors.values()],
  };
}

// Bind after Next has installed the history entry. Never put archive contents,
// API cursors or drafts in history.state, storage, or the server render.
export function useReadingResource(path, revision, watch = false, deferTotal = false) {
  const binding = useRef(null);
  const [result, setResult] = useState(null);
  useLayoutEffect(() => {
    if (!path) return;
    const view = enterView();
    const prior = binding.current;
    const manual =
      prior?.view === view &&
      prior.path === path &&
      prior.revision !== revision;
    const record = view.resources.get(path) ?? { generation: 0 };
    view.resources.set(path, record);
    const restored = Boolean(record.data) && !manual;
    const opened = record.opened;
    const controller = new AbortController();
    const { signal } = controller;
    let busy = false;
    let recheck = false;
    let timer;
    // Large filtered timelines can paint before their exact count. Keep the
    // count on the accepted page, not a newer page behind an update notice.
    // Likes and bookmarks replace a page object without changing its
    // generation. They must neither restart the count nor be overwritten.
    let requested = -1;
    let counting = -1;
    async function countPage(generation) {
      if (signal.aborted || generation !== record.generation) return;
      try {
        const url = path + (path.includes("?") ? "&" : "?") + "countOnly=1";
        const { total } = await api(url, { signal });
        if (!signal.aborted && generation === record.generation && Number.isInteger(total))
          record.data = { ...record.data, total };
      } catch {
        // A failed aggregate must never hide the posts.
      } finally {
        if (!signal.aborted && counting === generation) {
          counting = -1;
          publish();
        }
      }
    }
    // Hold this callback stable across head checks. A refresh must not
    // abort a continuation or start a second read of the same folded page.
    function revoke(error) {
      if (signal.aborted) return;
      record.data = record.preview = record.replyPages = record.pending = record.notice = null;
      record.error = error.message;
      record.errorStatus = error.status;
      record.generation++;
      publish();
      controller.abort();
    }
    const publish = () => {
      if (signal.aborted) return;
      const { data: page, generation } = record;
      if (deferTotal && page?.nextCursor && page.total == null && requested !== generation) {
        requested = counting = generation;
        queueMicrotask(() => countPage(generation));
      }
      setResult({
        ...record,
        counting: counting === generation,
        path,
        view,
        restored: restored && !opened,
        revoke,
        accept(top = 0) {
          if (!record.pending || signal.aborted) return;
          record.replyPages = null;
          record.data = record.pending;
          record.pending = record.notice = null;
          record.generation++;
          if (view.endpoint === path) view.extra = null;
          view.y = top;
          view.anchor = null;
          publish();
          window.scrollTo({ top, behavior: "instant" });
        },
      });
    };
    binding.current = { view, path, revision };
    if (record.data || record.preview) publish();

    async function refresh() {
      if (signal.aborted || busy) return;
      busy = true;
      clearTimeout(timer);
      try {
        const previous = record.pending ?? record.data;
        const check = !force && previous?.posts && path.startsWith("/feed");
        const url = check
          ? path +
            (path.includes("?") ? "&" : "?") +
            "checkHead=" +
            encodeURIComponent(previous.posts.map(identity).join(","))
          : path;
        const data = await api(url, { signal });
        if (signal.aborted) return;
        record.checked = Date.now();
        delete record.preview;
        if (check && data.unchanged) return;
        if (path === "/accounts" && record.data && !force) {
          // Update known identities and drop removed grants immediately.
          // Only newly visible authors wait for the reader to accept them.
          const visible = new Set();
          const unresolved = new Set();
          for (const author of record.data.accounts) {
            if (author.id) visible.add(author.id);
            else if (author.handle) unresolved.add(author.handle.toLowerCase());
          }
          record.data = {
            ...data,
            accounts: data.accounts.filter(
              (author) =>
                visible.has(author.id) ||
                unresolved.has(author.handle?.toLowerCase()),
            ),
          };
        }
        // An empty, authorized result can also mean a grant was revoked.
        // Old pages must not survive the refresh behind a "new posts" notice.
        if (record.data?.posts?.length && data.posts?.length === 0 && !data.nextCursor) {
          record.generation++;
          if (view.endpoint === path) view.extra = null;
          record.data = data;
        }
        const notice = !force && changes(record.data, data);
        // A pending head is not the list the reader is looking at. Retire
        // the old continuations only once they accept the update.
        if (!notice && path.startsWith("/posts/") && (force ||
            record.data?.replyCursor !== data.replyCursor ||
            record.data?.foldedReplyCursor !== data.foldedReplyCursor ||
            record.data?.foldedReplyCount !== data.foldedReplyCount)) {
          record.replyPages = null;
          record.generation++;
        }
        record.error = null;
        record.errorStatus = null;
        if (notice) {
          record.pending = data;
          record.notice = notice;
        } else {
          record.pending = record.notice = null;
          // Keep the rendered cards (and the cursor used for subsequent pages)
          // stable on revalidation, even if counters or media states changed.
          // Unchanged reply IDs say nothing about edits to the root post,
          // its poll or version history. Keep those in sync on revalidation.
          if (!record.data || force || !rows(data) || path.startsWith("/posts/"))
            record.data = data;
        }
        publish();
      } catch (error) {
        const revoked = [401, 403, 404, 410].includes(error.status);
        if (!signal.aborted && (!record.data || revoked)) {
          if (revoked) {
            if (path.startsWith("/posts/")) forgetThread(path);
            if (path.startsWith("/accounts/")) forgetProfile(path, record.data?.account?.id);
            if (view.endpoint === path) view.extra = null;
            record.generation++;
            delete record.preview;
            delete record.replyPages;
            record.data = record.pending = record.notice = null;
          }
          record.error = error.message;
          record.errorStatus = error.status;
          publish();
        }
      } finally {
        busy = force = false;
        if (!signal.aborted && recheck) {
          recheck = false;
          refresh();
        } else if (watch && !signal.aborted && !document.hidden)
          timer = setTimeout(refresh, 45000);
      }
    }
    function resume() {
      if (document.hidden) clearTimeout(timer);
      else if (watch || !record.checked || Date.now() - record.checked >= 20000) refresh();
    }
    function captured({ detail }) {
      // Revalidate only the active surface. A list keeps its current cursor
      // and shows the usual new-content notice instead of jumping to the top.
      const matches =
        detail?.section === "profile"
          ? path === "/accounts" || path === "/accounts/" + detail.authorId
          : path.startsWith("/feed");
      if (!matches) return;
      if (busy) recheck = true;
      else refresh();
    }
    let force = manual;
    if (path.startsWith("/posts/")) {
      // Paint the card synchronously. A discarded mount should never start
      // a second conversation request or consume the fast-reopen marker.
      queueMicrotask(() => {
        if (signal.aborted) return;
        delete record.opened;
        if (!restored || !opened || Date.now() - record.checked >= threadFreshMs)
          refresh();
      });
    } else if (restored && path.startsWith("/accounts") && Date.now() - record.checked < 20000) {
      if (watch) timer = setTimeout(refresh, 45000);
    } else queueMicrotask(refresh);
    window.addEventListener("archive-captured", captured);
    if (watch || path.startsWith("/accounts/")) {
      window.addEventListener("focus", resume);
      document.addEventListener("visibilitychange", resume);
    }
    return () => {
      controller.abort();
      clearTimeout(timer);
      window.removeEventListener("archive-captured", captured);
      window.removeEventListener("focus", resume);
      document.removeEventListener("visibilitychange", resume);
    };
  }, [path, revision, watch, deferTotal]);
  return path && result?.path === path ? result : {};
}
