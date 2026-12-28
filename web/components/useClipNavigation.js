import { createRef, useEffect, useMemo, useRef, useState } from "react";
import { localMedia } from "./client";
import { clipKey } from "./Repost";
import useMediaAvailability from "./useMediaAvailability";

// Subscribe only while the dialog is open. This shares pending IDs with the
// existing thumbnails, so a completed download can join the very next swipe.
function useAvailablePosts(posts) {
  const original = useMemo(
    () => posts?.flatMap((post) => post.media || []),
    [posts],
  );
  const available = useMediaAvailability(original);
  return useMemo(() => {
    if (available === original) return posts;
    let offset = 0;
    return posts.map((post) => {
      if (!post.media?.length) return post;
      const start = offset;
      offset += post.media.length;
      if (post.media.every((item, i) => available[start + i] === item))
        return post;
      return { ...post, media: available.slice(start, offset) };
    });
  }, [available, original, posts]);
}

// Only the active list contributes clips. Replies, nested quotes and unrelated
// recommendations must never be pulled into the viewer by following links.
function neighbors(posts, current, media, index) {
  const seen = new Set();
  const active = clipKey(current);
  let prev,
    found = false;
  for (const post of posts || [current]) {
    const key = clipKey(post);
    if (seen.has(key)) continue;
    seen.add(key);
    const items = key === active ? media : post.media || [];
    for (const [i, item] of items.entries()) {
      if (item.kind !== "video" || !localMedia(item.url)) continue;
      const target = { post, index: i };
      if (found) return { prev, next: target };
      if (key === active && i === index) found = true;
      else prev = target;
    }
  }
  return found ? { prev } : {};
}

export default function useClipNavigation(view, focus) {
  const { initial, videoFeed: feed, onIndexChange } = view;
  const posts = useAvailablePosts(feed?.posts);
  const [selection, select] = useState({ index: initial });
  const { index, other } = selection;
  const post = other
    ? (posts.find((p) => clipKey(p) === clipKey(other)) ?? other)
    : view.post;
  const items = other ? post.media : view.items;
  const [pending, setPending] = useState(null);
  const sessions = useRef(new Map());
  const video = items[index]?.kind === "video";
  const { prev, next } = useMemo(
    () => (video ? neighbors(posts, post, items, index) : {}),
    [video, posts, post, items, index],
  );

  useEffect(() => {
    if (!other) onIndexChange?.(index);
  }, [other, index, onIndexChange]);

  function go(target) {
    setPending(null);
    const key = clipKey(target.post);
    const other = key !== clipKey(view.post) ? target.post : undefined;
    if (other && !sessions.current.has(key)) {
      sessions.current.set(
        key,
        other.media.map(() => createRef()),
      );
    }
    focus();
    select({
      index: target.index,
      other,
      playback: other && sessions.current.get(key),
    });
  }
  function step(delta) {
    if (items[index + delta]) go({ post, index: index + delta });
  }
  function change(delta) {
    const target = delta === 1 ? next : prev;
    if (target) return go(target);
    if (delta === 1 && feed?.hasMore && !pending) {
      // Load at most one page per swipe, even on a long stretch of photos.
      setPending(selection);
      if (!feed.busy) feed.loadMore();
    }
  }
  useEffect(() => {
    if (!pending || feed.busy) return;
    if (pending === selection && next) go(next);
    else setPending(null);
  }, [pending, feed?.busy, selection, next]);

  return {
    index,
    items,
    post,
    step,
    playback: other ? selection.playback : view.playback,
    actions: other ? feed.actionsFor(post, "stage") : view.actions,
    sideActions: other ? feed.actionsFor(post, "panel") : view.sideActions,
    canBlock: other ? !!post.author?.id : view.canBlock,
    vertical: video
      ? {
          prev,
          next,
          change,
          hasMore: feed?.hasMore,
          busy: feed?.busy,
          error: feed?.moreError,
        }
      : null,
  };
}
