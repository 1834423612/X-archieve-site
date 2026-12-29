"use client";

import { useCallback, useSyncExternalStore } from "react";
import { api } from "./client";

// One clock for cards, quotes and the media panel. Keep a bounded set of
// results across in-document navigation without changing the reading cursor.
const snapshots = new Map();
const visible = new Map();
const minute = 60000;
const intervals = [1, 5, 15, 60, 360, 1440, 10080];
const settle = 3000;
let timer, active, nextBatch = 0;

export function clearPollResults() {
  clearTimeout(timer);
  active?.abort();
  active = null;
  nextBatch = 0;
  visible.clear();
  snapshots.clear();
  document.removeEventListener("visibilitychange", schedule);
}

function schedule() {
  clearTimeout(timer);
  if (active || document.hidden || !visible.size) return;
  let due = Infinity;
  for (const id of visible.keys()) due = Math.min(due, snapshots.get(id).due);
  if (due < Infinity) {
    // Coalesce intersections in the same frame. Avoid timer overflow on
    // malformed or distant dates by waking at most a day ahead.
    const delay = Math.max(250, Math.max(nextBatch, due) - Date.now());
    timer = setTimeout(refresh, Math.min(delay, 24 * 60 * minute));
  }
}

function retry(entry) {
  const delay = intervals[Math.min(entry.attempt++, intervals.length - 1)];
  entry.due = Math.max(Date.now() + delay * minute, entry.ends + settle);
}

function setDeadline(entry, ends) {
  if (!ends || entry.ends === ends || entry.due === Infinity) return false;
  entry.ends = ends;
  entry.attempt = 0;
  entry.due = ends + settle;
  return true;
}

async function refresh() {
  if (active || document.hidden) return;
  const ids = [];
  for (const id of visible.keys()) {
    if (snapshots.get(id).due <= Date.now()) ids.push(id);
    if (ids.length === 32) break;
  }
  if (!ids.length) return schedule();
  const request = new AbortController();
  active = request;
  const timeout = setTimeout(() => request.abort(), 15000);
  try {
    const { polls } = await api("/polls?ids=" + ids.join(","), {
      signal: request.signal,
    });
    if (active !== request) return;
    if (!polls || typeof polls !== "object" || Array.isArray(polls))
      throw new Error("未收到投票结果");
    for (const id of ids) {
      const entry = snapshots.get(id);
      if (!entry) continue;
      const poll = polls[id];
      // The server omits inaccessible or absent posts. Do not keep probing.
      if (!poll) {
        entry.due = Infinity;
        continue;
      }
      entry.poll = poll;
      if (poll.final === true) entry.due = Infinity;
      else if (!setDeadline(entry, Date.parse(poll.endsAt))) retry(entry);
      visible.get(id)?.forEach((notify) => notify());
    }
  } catch {
    // A transient error must not replace the last archived distribution.
    if (active !== request) return;
    for (const id of ids) {
      const entry = snapshots.get(id);
      if (entry) retry(entry);
    }
  } finally {
    clearTimeout(timeout);
    if (active === request) {
      active = null;
      nextBatch = Date.now() + 2000;
      schedule();
    }
  }
}

function watch(id, ends, notify) {
  const entry = snapshots.get(id) ?? {
    ends,
    // Unknown deadlines get a first check after ten minutes, then hourly
    // or less. A known deadline gets a brief grace period for the worker.
    due: ends ? ends + settle : Date.now() + 10 * minute,
    attempt: ends ? 0 : 3,
  };
  if (!entry.ends) setDeadline(entry, ends);
  snapshots.delete(id);
  snapshots.set(id, entry);
  if (!visible.size) document.addEventListener("visibilitychange", schedule);
  if (!visible.has(id)) visible.set(id, new Set());
  visible.get(id).add(notify);
  if (snapshots.size > 128) {
    for (const key of snapshots.keys()) {
      if (!visible.has(key)) snapshots.delete(key);
      if (snapshots.size <= 128) break;
    }
  }
  schedule();
  notify();
}

function unwatch(id, notify) {
  const group = visible.get(id);
  if (!group?.delete(notify)) return;
  if (!group.size) visible.delete(id);
  if (!visible.size) document.removeEventListener("visibilitychange", schedule);
  schedule();
}

const noResult = () => null;

export default function usePollResult(id, poll, element) {
  const ends = Date.parse(poll.endsAt) || 0;
  const subscribe = useCallback((notify) => {
    let mounted = true;
    const observer = new IntersectionObserver((entries) => {
      if (!mounted) return;
      const entry = entries.at(-1);
      if (entry.isIntersecting) watch(id, ends, notify);
      else unwatch(id, notify);
    });
    observer.observe(element.current);
    return () => {
      mounted = false;
      observer.disconnect();
      unwatch(id, notify);
    };
  }, [id, ends, element]);
  const latest = useSyncExternalStore(
    subscribe, () => snapshots.get(id)?.poll ?? null, noResult,
  );
  if (!latest || (!latest.final && latest.totalVotes < poll.totalVotes)) return poll;
  return latest;
}
