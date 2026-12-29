"use client";

import { useEffect, useState } from "react";

// A document keeps its own expected identity even if a different tab
// changes the cookie. The server still authenticates each request.
let viewer = null;
export function setViewer(user) {
  viewer = user ? String(user.id) : null;
}

export function viewerHeaders() {
  return viewer ? { "X-Archive-User": viewer } : {};
}

export function viewerUrl(url) {
  if (!viewer || !url?.startsWith("/api/")) return url;
  const parsed = new URL(url, "http://localhost");
  parsed.searchParams.set("viewer", viewer);
  return parsed.pathname + parsed.search;
}

export function downloadUrl(url) {
  return url + (url.includes("?") ? "&" : "?") + "proxy=1";
}

export async function api(path, options = {}) {
  const response = await fetch("/api" + path, {
    cache: "no-store",
    ...options,
    headers: {
      ...(path === "/auth/session" ? {} : viewerHeaders()),
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...options.headers,
    },
  });
  if (
    response.status === 401 &&
    !/^\/auth\/(add|login|register|session|logout)$/.test(path)
  ) {
    window.dispatchEvent(new Event("archive-session-expired"));
  }
  let data;
  try {
    data = await response.json();
  } catch {
    /* A stopped API can produce a text proxy error. */
  }
  if (!response.ok || !data) {
    if (response.status === 409 && data?.code === "account_changed")
      window.dispatchEvent(new Event("archive-account-changed"));
    const message = [data?.detail, data?.error, data?.message].find(
      (value) => typeof value === "string",
    );
    const error = new Error(
      message ||
        (response.status >= 500
          ? "归档服务暂时无法连接。请确认本机服务已启动。"
          : `读取归档失败（${response.status}）`),
    );
    error.status = response.status;
    error.code = data?.code;
    error.retryAfter = response.headers.get("Retry-After");
    throw error;
  }
  return data;
}

export function mutate(path, method, value) {
  return api(path, {
    method,
    body: value === undefined ? undefined : JSON.stringify(value),
  });
}

export function useResource(path, revision = 0, keepVisible = false) {
  const [result, set] = useState(null);
  const key = JSON.stringify([path, revision]);
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    api(path, { signal: controller.signal }).then(
      (data) => {
        if (!controller.signal.aborted) set({ key, path, data });
      },
      (error) => {
        if (!controller.signal.aborted) set({ key, error: error.message });
      },
    );
    return () => controller.abort();
  }, [path, key]);
  return result?.key === key || (keepVisible && path && result?.path === path)
    ? result
    : {};
}

export function localMedia(url) {
  if (
    typeof url !== "string" ||
    !/^\/api\/media\//.test(url) ||
    /[\\\s]/.test(url)
  )
    return null;
  const parsed = new URL(url, "http://localhost");
  return parsed.origin === "http://localhost" &&
    parsed.pathname.startsWith("/api/media/")
    ? viewerUrl(parsed.pathname + parsed.search)
    : null;
}

export const kinds = {
  original: "原创",
  reply: "回复",
  repost: "转帖",
  media: "媒体",
  article: "文章",
  quote: "引用",
};
const dateFormats = [false, true].map(
  (time) =>
    new Intl.DateTimeFormat("zh-CN", {
      year: "numeric",
      month: "short",
      day: "numeric",
      ...(time ? { hour: "2-digit", minute: "2-digit" } : {}),
    }),
);
export const dateLabel = (value, time = false) => {
  if (!value || Number.isNaN(Date.parse(value))) return "日期未知";
  return dateFormats[time ? 1 : 0].format(new Date(value));
};

export function queryPath(path, values) {
  const search = new URLSearchParams(
    Object.entries(values).filter(([, value]) => Boolean(value)),
  );
  return search.size ? path + "?" + search.toString() : path;
}
