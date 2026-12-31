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

const issues = {
  too_large: "超过抓取大小上限，请核对本站和 Worker 的限制",
  local_limit: "超过本站下载或临时存储大小限制",
  worker_limit: "Cloudflare Worker 资源超限",
  worker_daily: "Cloudflare Worker 今日额度已用完",
  worker_busy: "Cloudflare Worker 正忙或已限流",
  worker_config: "Worker 鉴权或存储绑定异常",
  worker_connection: "本站与 Worker 通信异常",
  storage: "归档存储写入或读取失败",
  integrity: "存储校验不一致，未采用该副本",
  format: "未通过媒体格式校验",
  incomplete: "媒体传输不完整",
  network: "下载连接异常或超时",
  manual: "手动暂停",
  unavailable: "来源未提供可保存的媒体",
  missing: "已归档文件缺少可用副本",
  unknown: "未能确定原因，请查看任务日志",
};

export function mediaIssueLabel(code) {
  if (typeof code !== "string") return "";
  if (Object.hasOwn(issues, code)) return issues[code];
  const status = code.match(/^upstream_([1-5]\d\d)$/)?.[1];
  if (!status) return "";
  if (status === "403") return "X 媒体源拒绝访问（403）";
  if (status === "429") return "X 媒体源限流（429）";
  return "X 媒体源返回 " + status;
}

export function previewErrorLabel(code) {
  const label = "已归档 · 预览读取失败";
  if (code === 2) return label + "（网络中断）";
  if (code === 3) return label + "（浏览器解码失败）";
  if (code === 4) return label + "（无法读取或不支持此格式）";
  return label;
}

export function mediaStatusLabel(item) {
  const label = typeof item?.status === "string" && Object.hasOwn(labels, item.status)
    ? labels[item.status]
    : "媒体尚未保存";
  const reason = mediaIssueLabel(item?.issue);
  if (item?.issue === "local_limit" && item.status === "too_large") return reason + "，已暂停";
  return reason && item?.status !== "too_large" ? label + " · " + reason : label;
}

const pending = new Set(["queued", "retrying", "downloading"]);
const batchSize = 64;
const gap = 2000;
const interval = 15000;
const entries = new Map();
// Keep only a bounded hint for cached cards that are currently unmounted.
// No URLs, permissions or completed responses are shared across mounts.
const retried = new Map();

export function resumeMedia(id) {
  if (!id) return;
  id = String(id);
  retried.delete(id);
  retried.set(id, Date.now() + 10 * 60 * 1000);
  if (retried.size > 128) retried.delete(retried.keys().next().value);
  const entry = entries.get(id);
  if (!entry) return;
  // Replacing the entry also discards a stale in-flight poll for this ID.
  entries.set(id, {
    listeners: entry.listeners,
    due: 0,
    revision: ++revision,
    value: { status: "retrying" },
  });
  for (const notify of entry.listeners) notify();
  clearTimeout(timer);
  timer = null;
  schedule();
}

let timer,
  active,
  revision = 0,
  nextBatch = 0,
  failures = 0;

function trackedId(item) {
  if (!item || !Object.hasOwn(labels, item.status) || item.status === "unavailable" || localMedia(item.url)) return;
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
    issue: mediaIssueLabel(item?.issue) ? item.issue : null,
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
      if (entry.due === Infinity && update.status !== "ready") retried.delete(id);
      entries.delete(id);
      entries.set(id, entry);
      if (entry.value?.status === update.status && entry.value?.issue === update.issue) continue;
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
  const tokens = key ? key.split(",") : [];
  const ids = tokens.map((token) => token.slice(1));
  return {
    subscribe(notify) {
      if (!ids.length) return () => {};
      if (!entries.size) {
        nextBatch = Math.max(nextBatch, Date.now() + gap);
        document.addEventListener("visibilitychange", visibilityChanged);
      }
      for (const token of tokens) {
        const id = token.slice(1);
        const check = token[0] === "+" || retried.get(id) > Date.now();
        if (!entries.has(id)) {
          entries.set(id, { listeners: new Set(), due: check ? 0 : Infinity });
        }
        const entry = entries.get(id);
        if (check && !entry.value) entry.due = 0;
        entry.listeners.add(notify);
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
    () => {
      const tokens = new Map();
      for (const item of items || []) {
        const id = trackedId(item);
        if (id && (!tokens.has(id) || pending.has(item.status)))
          tokens.set(id, (pending.has(item.status) ? "+" : "-") + id);
      }
      return [...tokens.values()].join(",");
    },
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
      const update = entries.get(trackedId(item))?.value;
      if (!update || (update.status === item.status && update.issue === item.issue)) return;
      if (result === items) result = items.slice();
      result[index] = { ...item, issue: null, ...update };
    });
    return result;
  }, [items, version]);
}
