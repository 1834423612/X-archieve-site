"use client";

import { useMemo, useSyncExternalStore } from "react";
import { api, localMedia } from "./client";

const labels = {
  queued: "等待下载",
  downloading: "正在保存",
  retrying: "等待重试",
  failed: "保存失败",
  paused: "保存已暂停",
  too_large: "超过抓取大小上限，已暂停",
  unavailable: "来源未提供媒体",
  missing: "存档副本缺失",
};

export function mediaStatusLabel(item) {
  return typeof item?.status === "string" && Object.hasOwn(labels, item.status)
    ? labels[item.status]
    : "媒体尚未保存";
}

const pending = new Set(["queued", "retrying", "downloading"]);
const batchSize = 64;
const gap = 2000;
const interval = 15000;
const entries = new Map();
let timer,
  active,
  revision = 0,
  nextBatch = 0,
  failures = 0;

function pendingId(item) {
  if (!pending.has(item?.status) || localMedia(item.url)) return;
  const id = String(item.id);
  if (
    /^[1-9]\d{0,18}$/.test(id) &&
    (id.length < 19 || id <= "9223372036854775807")
  )
    return id;
}

function sanitize(id, item) {
  if (item?.status === "ready" && item.url === "/api/media/" + id) {
    const update = { status: "ready", url: item.url };
    for (const key of ["width", "height", "duration"])
      if (Number.isFinite(item[key]) && item[key] > 0) update[key] = item[key];
    return update;
  }
  // Omitted or inaccessible rows never disclose a URL or trigger more reads.
  return {
    status:
      typeof item?.status === "string" && Object.hasOwn(labels, item.status)
        ? item.status
        : null,
  };
}

// One clock per page, even when the same attachment appears in multiple
// quotes, cards and the viewer. Rotate batches so long feeds cannot starve.
function schedule() {
  if (timer || active || document.hidden) return;
  let due = Infinity;
  for (const entry of entries.values()) due = Math.min(due, entry.due);
  if (due < Infinity)
    timer = setTimeout(
      poll,
      Math.max(250, Math.max(due, nextBatch) - Date.now()),
    );
}

function visibilityChanged() {
  clearTimeout(timer);
  timer = null;
  if (document.hidden || !entries.size) active?.abort();
  else schedule();
}

async function poll() {
  timer = null;
  if (document.hidden || active) return;
  const batch = [];
  for (const [id, entry] of entries) {
    if (entry.due <= Date.now()) batch.push([id, entry]);
    if (batch.length === batchSize) break;
  }
  if (!batch.length) return schedule();
  const request = new AbortController();
  active = request;
  const timeout = setTimeout(() => request.abort(), 15000);
  try {
    const ids = batch.map(([id]) => id).join(",");
    const data = await api("/media-status?ids=" + ids, {
      signal: request.signal,
    });
    const rows = new Map(data.media.map((item) => [item.id, item]));
    failures = 0;
    const changed = new Set();
    for (const [id, entry] of batch) {
      if (entries.get(id) !== entry) continue;
      const update = sanitize(id, rows.get(id));
      entry.due = pending.has(update.status) ? Date.now() + interval : Infinity;
      entries.delete(id);
      entries.set(id, entry);
      if (entry.value?.status === update.status) continue;
      entry.value = update;
      entry.revision = ++revision;
      for (const notify of entry.listeners) changed.add(notify);
    }
    for (const notify of changed) notify();
  } catch {
    if (!document.hidden && entries.size) failures = Math.min(4, failures + 1);
  } finally {
    clearTimeout(timeout);
    active = null;
    nextBatch = Date.now() + (failures ? interval * 2 ** (failures - 1) : gap);
    schedule();
  }
}

function subscription(key) {
  const ids = key ? key.split(",") : [];
  return {
    subscribe(notify) {
      if (!ids.length) return () => {};
      if (!entries.size) {
        nextBatch = Math.max(nextBatch, Date.now() + gap);
        document.addEventListener("visibilitychange", visibilityChanged);
      }
      for (const id of ids) {
        if (!entries.has(id)) entries.set(id, { listeners: new Set(), due: 0 });
        entries.get(id).listeners.add(notify);
      }
      schedule();
      return () => {
        for (const id of ids) {
          const { listeners } = entries.get(id);
          listeners.delete(notify);
          if (!listeners.size) entries.delete(id);
        }
        if (!entries.size) {
          document.removeEventListener("visibilitychange", visibilityChanged);
          failures = 0;
          visibilityChanged();
        }
      };
    },
    read() {
      let latest = 0;
      for (const id of ids)
        latest = Math.max(latest, entries.get(id)?.revision || 0);
      return latest;
    },
  };
}

const serverSnapshot = () => 0;

export default function useMediaAvailability(items) {
  const key = useMemo(
    () => [...new Set(items?.map(pendingId).filter(Boolean))].join(","),
    [items],
  );
  const store = useMemo(() => subscription(key), [key]);
  const version = useSyncExternalStore(
    store.subscribe,
    store.read,
    serverSnapshot,
  );
  return useMemo(() => {
    if (!version) return items;
    let result = items;
    items.forEach((item, index) => {
      const update = entries.get(pendingId(item))?.value;
      if (!update || update.status === item.status) return;
      if (result === items) result = items.slice();
      result[index] = { ...item, ...update };
    });
    return result;
  }, [items, version]);
}
