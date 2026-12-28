"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { api } from "./client";

function inFilter(job, filter) {
  switch (filter) {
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
  const rows = [...document.querySelectorAll("[data-job-id]")];
  const visible = rows.filter((row) => {
    const box = row.getBoundingClientRect();
    return box.bottom > 110 && box.top < window.innerHeight;
  });
  const active =
    visible.find((row) => row.contains(document.activeElement)) ??
    visible.find((row) => row.querySelector("details[open]")) ??
    visible[0];
  if (
    !active ||
    (!active.querySelector("details[open]") && window.scrollY < 140)
  )
    return null;
  return {
    element: active,
    y: active.getBoundingClientRect().top,
    scroll: window.scrollY,
  };
}

function nextPoll(data) {
  let delay = data.activity?.running || data.privateFx?.activeId ? 3500 : 7500;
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
    ...(data.routeCooldowns ?? []).map((r) => r.until),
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

export function useQueueData(filter, page, ready, pins) {
  const [snapshot, setSnapshot] = useState(null);
  const [revision, reload] = useState(0);
  const [refreshing, setRefreshing] = useState(false);
  const current = useRef(null);
  const opening = useRef(null);
  const restore = useRef(null);
  const order = useRef(false);
  const key = filter + "/" + page;
  const pinKey = filter === "tracked" ? pins.join(",") : "";
  useLayoutEffect(() => {
    const anchor = restore.current;
    restore.current = null;
    if (
      !anchor?.element.isConnected ||
      Math.abs(window.scrollY - anchor.scroll) > 2
    )
      return;
    const dy = anchor.element.getBoundingClientRect().top - anchor.y;
    if (Math.abs(dy) > 1) window.scrollBy({ top: dy, behavior: "instant" });
  }, [snapshot]);
  useEffect(() => {
    if (!ready) return;
    const controller = new AbortController();
    const { signal } = controller;
    const queryFilter = ["targets", "tracked", "private"].includes(filter)
      ? "all"
      : filter;
    let timer;
    async function load() {
      let delay = 8000;
      const previous = current.current?.key === key ? current.current : null;
      const watchList =
        filter === "tracked"
          ? pinKey.split(",")
          : ["targets", "private", "running"].includes(filter)
            ? []
            : (previous?.data?.jobs ?? []).map((j) => String(j.id));
      const watch = watchList
        .filter((id) => /^[1-9]\d{0,18}$/.test(id))
        .slice(0, 30);
      const path =
        "/crawl?filter=" +
        queryFilter +
        "&page=" +
        page +
        (watch.length ? "&watch=" + watch.join(",") : "");
      try {
        const data = await api(path, { signal });
        if (signal.aborted) return;
        const rows = data.jobs ?? [];
        const map = new Map(
          [...rows, ...(data.watched ?? [])].map((j) => [String(j.id), j]),
        );
        const oldIds = previous?.data?.jobs?.map((j) => String(j.id)) ?? [];
        const samePage = previous?.data?.page === data.page;
        const freeze = !!(
          previous?.data &&
          samePage &&
          !order.current &&
          !["private", "targets", "tracked", "running"].includes(filter)
        );
        let outside = 0;
        if (filter === "tracked") {
          data.jobs = pinKey
            .split(",")
            .map((id) => map.get(id))
            .filter(Boolean);
          data.page = 1;
          data.pages = 1;
        } else if (freeze) {
          const retained = oldIds
            .map((id) => map.get(id))
            .filter((j) => j && inFilter(j, filter));
          const keep = new Set(retained.map((j) => String(j.id)));
          const extra = rows.filter((j) => !keep.has(String(j.id)));
          data.jobs = [...retained, ...extra].slice(0, rows.length);
          outside = Math.max(
            0,
            retained.length + extra.length - data.jobs.length,
          );
        }
        delay = nextPoll(data);
        restore.current = samePage && !order.current ? keepPosition() : null;
        order.current = false;
        if (data.activity && !opening.current) {
          const { queued, running, retrying } = data.activity;
          opening.current = {
            queued,
            running,
            retrying,
            total: queued + running + retrying,
          };
        }
        current.current = {
          data,
          key,
          updated: new Date(),
          outside,
          opening: opening.current,
        };
        setSnapshot(current.current);
      } catch (error) {
        if (!signal.aborted)
          setSnapshot({ ...previous, key, error: error.message });
      } finally {
        if (!signal.aborted) {
          setRefreshing(false);
          timer = setTimeout(() => {
            if (!document.hidden) load();
          }, delay);
        }
      }
    }
    const visible = () => {
      if (document.hidden) clearTimeout(timer);
      else reload((n) => n + 1);
    };
    if (!document.hidden) load();
    document.addEventListener("visibilitychange", visible);
    return () => {
      controller.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [key, revision, ready, page, filter, pinKey]);
  const refresh = (latest = false) => {
    if (latest === true) order.current = true;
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
