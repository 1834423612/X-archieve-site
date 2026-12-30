"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { api } from "./client";
import { useViewState } from "./useViewMemory";

function inFilter(job, filter) {
  switch (filter) {
    case "first":
      return job.firstCapture;
    case "running":
      return job.state === "leased";
    case "active":
      return ["ready", "leased"].includes(job.state);
    case "retry":
      return job.autoRetry;
    case "queued":
      return job.state === "ready" && !job.autoRetry;
    case "partial":
      return job.needsCoverage;
    case "done":
      return job.state === "succeeded" && !job.needsCoverage;
    case "paused":
      return ["paused", "dead_letter"].includes(job.state);
    default:
      return true;
  }
}

function keepPosition() {
  const rows = [...document.querySelectorAll('[data-reading-item^="crawl-"]')];
  const visible = rows.filter((row) => {
    const box = row.getBoundingClientRect();
    return box.bottom > 110 && box.top < window.innerHeight;
  });
  const active =
    visible.find((row) => row.contains(document.activeElement)) ??
    visible.find((row) => row.querySelector("details[open]"));
  // At the head, let newly arrived tasks appear in place. Further down the
  // list, preserve a neighbour if the current task leaves this filter.
  if (!visible.length || (!active && rows[0].getBoundingClientRect().top >= 105))
    return null;
  return {
    rows: [active, ...visible].filter(Boolean).map((element) => ({
      element,
      y: element.getBoundingClientRect().top,
    })),
    scroll: window.scrollY,
  };
}

function expandedIds() {
  return [...document.querySelectorAll("[data-job-id] details[open]")]
    .map((el) => el.closest("[data-job-id]").dataset.jobId);
}

function cachedPage(pages, key) {
  // Every filter includes the full target list and private session. Use the
  // latest successful snapshot without changing which jobs a filter shows.
  if (key !== "targets/1" && key !== "private/1") return pages.get(key);
  const latest = [...pages.values()].at(-1);
  return latest && { ...latest, key };
}

const idlePollMs = 7500;
const wakeGraceMs = 3000;

function untilPoll(refreshAt) {
  const remaining = refreshAt - Date.now();
  // Treat an unexpected backwards clock change as an expired snapshot.
  return remaining > 0 && remaining <= idlePollMs ? remaining : 0;
}

function nextPoll(data) {
  let delay = data.activity?.running || data.privateFx?.activeId ? 3500 : idlePollMs;
  if (
    [data.privateFx?.blocked, data.privateFx?.bindingBlocked].some(
      (v) => v === "busy" || v === "interval",
    )
  )
    delay = 2000;
  for (const at of [
    data.providerCoolingUntil,
    data.mirrorCoolingUntil,
    data.poolEnabled && data.poolCoolingUntil,
    // Pacing can change after each page. Normal polling already refreshes
    // these short hints without scheduling an extra full dashboard request.
    ...(data.routeCooldowns ?? []).filter((r) => !r.pacing).map((r) => r.until),
    data.activity?.nextRetryAt,
    data.activity?.nextQueuedAt,
    data.privateFx?.nextAt,
    data.privateFx?.bindingNextAt,
    ...(data.privateFx?.targets ?? []).map((t) => t.run?.nextAt),
  ]) {
    const wait = Date.parse(at) - Date.now();
    if (wait > 0) delay = Math.min(delay, Math.max(wait + 120, 650));
  }
  return delay;
}

export function useQueueData(filter, page, ready, pins, scope, privateTotals) {
  // Share a bounded set of successful pages between visits to this section.
  // No validator means useViewState never puts queue contents into storage.
  const [initial] = useState(() => new Map());
  const [pages] = useViewState("crawl-results." + scope, initial);
  const [snapshot, setSnapshot] = useState(null);
  const [revision, reload] = useState(0);
  const [refreshing, setRefreshing] = useState(false);
  const current = useRef(null);
  const opening = useRef(null);
  const restore = useRef(null);
  const jumpToLatest = useRef(false);
  const key = filter + "/" + page;
  const pinKey = filter === "tracked" ? pins.join(",") : "";
  useLayoutEffect(() => {
    if (!ready) return;
    const previous = cachedPage(pages, key);
    if (!previous) return;
    current.current = previous;
    opening.current ??= previous.opening;
    setSnapshot(previous);
  }, [key, pages, ready]);
  useLayoutEffect(() => {
    const position = restore.current;
    restore.current = null;
    if (!position || Math.abs(window.scrollY - position.scroll) > 2) return;
    const anchor = position.rows.find(({ element }) => element.isConnected);
    if (!anchor) return;
    const dy = anchor.element.getBoundingClientRect().top - anchor.y;
    if (Math.abs(dy) > 1) window.scrollBy({ top: dy, behavior: "instant" });
  }, [snapshot]);
  useEffect(() => {
    if (!ready) return;
    const queryFilter = ["targets", "tracked", "private"].includes(filter)
      ? "all"
      : filter;
    let timer, pending, wakeTimer;
    let startedAt = 0;
    let refreshAt = 0;
    function stop() {
      clearTimeout(timer);
      clearTimeout(wakeTimer);
      pending?.abort();
      pending = null;
    }
    async function load() {
      if (document.hidden || pending) return;
      // Only this GET can be cancelled and scheduled again. Mutations use a
      // separate request and may have committed even when the device slept.
      const controller = new AbortController();
      const { signal } = controller;
      pending = controller;
      startedAt = Date.now();
      refreshAt = 0;
      timer = setTimeout(() => controller.abort(), 25_000);
      let delay = 8000;
      const previous = current.current?.key === key ? current.current : null;
      const watchList =
        filter === "tracked"
          ? pinKey.split(",")
          : ["targets", "private"].includes(filter)
            ? []
            : expandedIds();
      const watch = [...new Set(watchList)]
        .filter((id) => /^[1-9]\d{0,18}$/.test(id))
        .slice(0, 30);
      const path =
        "/crawl?filter=" +
        queryFilter +
        "&page=" +
        page +
        (watch.length ? "&watch=" + watch.join(",") : "") +
        (privateTotals ? "" : "&privateTotals=defer");
      try {
        const data = await api(path, { signal });
        if (signal.aborted) return;
        const rows = data.jobs ?? [];
        const map = new Map(
          [...rows, ...(data.watched ?? [])].map((j) => [String(j.id), j]),
        );
        const samePage = previous?.data && previous.data.page === data.page;
        if (filter === "tracked") {
          data.jobs = pinKey
            .split(",")
            .map((id) => map.get(id))
            .filter(Boolean);
          data.page = 1;
          data.pages = 1;
        } else if (samePage && data.watched?.length) {
          // A moved, expanded task may stay open alongside the current page.
          // Only use fresh rows that the server still exposes to this reader.
          const expanded = new Set(expandedIds());
          const shown = new Set(rows.map((j) => String(j.id)));
          previous.data.jobs.forEach(({ id }, index) => {
            id = String(id);
            const task = map.get(id);
            if (expanded.has(id) && !shown.has(id) && task && inFilter(task, filter)) {
              rows.splice(index, 0, task);
              shown.add(id);
            }
          });
        }
        delay = nextPoll(data);
        restore.current = samePage && !jumpToLatest.current ? keepPosition() : null;
        jumpToLatest.current = false;
        if (data.activity && !opening.current) {
          const { queued, running, retrying } = data.activity;
          opening.current = {
            queued,
            running,
            retrying,
            total: queued + running + retrying,
          };
        }
        refreshAt = Date.now() + delay;
        current.current = {
          data,
          key,
          updated: new Date(),
          refreshAt,
          opening: opening.current,
        };
        // The auxiliary views request the unfiltered first page, so a return
        // to All can reuse that response. Tracked jobs are a projection only.
        const cacheKey = filter === "targets" || filter === "private" ? "all/1" : key;
        pages.delete(cacheKey);
        pages.set(cacheKey, { ...current.current, key: cacheKey });
        if (pages.size > 8) pages.delete(pages.keys().next().value);
        setSnapshot(current.current);
      } catch (error) {
        if (pending !== controller) return;
        if ([401, 403].includes(error.status) || error.code === "account_changed") {
          pages.clear();
          current.current = opening.current = null;
          setSnapshot({ key, error: error.message });
          return;
        }
        const message = signal.aborted
          ? "抓取状态读取超时，稍后自动重试。"
          : error instanceof TypeError
            ? "暂时无法连接抓取服务，稍后自动重试。"
            : error.message;
        setSnapshot({ ...previous, key, error: message });
      } finally {
        if (pending === controller) {
          clearTimeout(timer);
          clearTimeout(wakeTimer);
          pending = null;
          setRefreshing(false);
          timer = setTimeout(load, delay);
        }
      }
    }
    function restart() {
      stop();
      refreshAt = 0;
      if (!document.hidden) timer = setTimeout(load, 100);
    }
    function resume(event) {
      if (event.type === "pageshow" && !event.persisted) return;
      if (event.type === "online" || event.type === "pageshow") return restart();
      if (document.hidden) return stop();
      // Short window switches should neither duplicate a database read nor
      // postpone the next poll. A restored page or connection always reloads.
      const remaining = untilPoll(refreshAt);
      if (remaining) {
        clearTimeout(timer);
        timer = setTimeout(load, remaining);
        return;
      }
      // A laptop can wake without a visibility change. Give a recent GET
      // time to finish, but never extend the grace period on repeated focus.
      const age = Date.now() - startedAt;
      if (pending && age >= 0 && age < wakeGraceMs) {
        clearTimeout(wakeTimer);
        wakeTimer = setTimeout(restart, wakeGraceMs - age);
        return;
      }
      restart();
    }
    function offline() {
      stop();
      refreshAt = 0;
      setRefreshing(false);
      const previous = current.current?.key === key ? current.current : null;
      setSnapshot({ ...previous, key, error: "网络已断开，恢复后将自动刷新抓取状态。" });
      // A local archive can remain reachable without Internet access.
      if (!document.hidden) timer = setTimeout(load, 30_000);
    }
    const events = {
      online: resume,
      offline,
      pageshow: resume,
      pagehide: stop,
      focus: resume,
    };
    // On a quick return, keep the original polling deadline. Never delay
    // explicit refreshes, mutations, watch-list changes or a stale page.
    const cached = cachedPage(pages, key);
    const needTotals = privateTotals &&
      cached?.data?.privateFx?.targets?.some((item) => item.saved === null);
    if (cached && filter !== "tracked" && !needTotals) refreshAt = cached.refreshAt;
    // A synchronous remount or a superseding filter can cancel before
    // dispatch. Aborting after fetch starts can leave a full DB read running.
    timer = setTimeout(load, untilPoll(refreshAt));
    document.addEventListener("visibilitychange", resume);
    for (const [event, handler] of Object.entries(events))
      window.addEventListener(event, handler);
    return () => {
      stop();
      document.removeEventListener("visibilitychange", resume);
      for (const [event, handler] of Object.entries(events))
        window.removeEventListener(event, handler);
    };
  }, [key, revision, ready, page, filter, pinKey, pages, privateTotals]);
  const refresh = (latest = false) => {
    if (latest === true) jumpToLatest.current = true;
    // A write may move jobs between filters. Keep rows visible, but expire
    // only snapshots that predate this refresh, not each subsequent visit.
    for (const [id, entry] of pages) pages.set(id, { ...entry, refreshAt: 0 });
    setRefreshing(true);
    reload((n) => n + 1);
  };
  return {
    ...(snapshot?.key === key ? snapshot : null),
    summary: snapshot?.data,
    opening: snapshot?.opening,
    refresh,
    refreshing,
  };
}
