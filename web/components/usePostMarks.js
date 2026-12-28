"use client";

import {
  useCallback,
  useEffectEvent,
  useLayoutEffect,
  useState,
  useSyncExternalStore,
} from "react";
import { mutate } from "./client";
import { createPostMarks } from "./post-marks.mjs";
import { rememberPostMarks } from "./reading-position";

const collections = new Set();

const marks = createPostMarks(
  (id, values) =>
    mutate("/posts/" + encodeURIComponent(id) + "/marks", "PUT", values),
  (id, values, ok) => {
    rememberPostMarks(id, values);
    for (const update of collections) update(id, values);
    if (ok && "bookmarked" in values)
      window.dispatchEvent(
        new CustomEvent("archive-bookmark", { detail: values.bookmarked }),
      );
  },
);

export function useMarkSnapshot(id) {
  return useSyncExternalStore(
    useCallback((notify) => marks.subscribe(id, notify), [id]),
    () => marks.read(id),
    () => null,
  );
}

export function usePostMarks(post) {
  const snapshot = useMarkSnapshot(post.id);
  return {
    current: snapshot ? { ...post, ...snapshot.values } : post,
    error: snapshot?.error,
    toggle: (key) => marks.toggle(post.id, key, !!post[key]),
  };
}

// A pending removal must not unmount the card in Likes or Bookmarks. Only
// update collection membership and stored pages after a write settles.
export function useConfirmedMarks(onChange) {
  const [confirmed, setConfirmed] = useState({});
  const changed = useEffectEvent((values) => onChange?.(values));
  useLayoutEffect(() => {
    function update(id, values) {
      setConfirmed((old) => ({ ...old, [id]: { ...old[id], ...values } }));
      changed(values);
    }
    collections.add(update);
    return () => {
      collections.delete(update);
    };
  }, []);
  return confirmed;
}
