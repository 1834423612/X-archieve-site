"use client";

import { useLayoutEffect, useState } from "react";
import { enterView } from "./reading-position";

// Only harmless UI preferences are persisted. An in-memory field on the
// exact history entry always wins over a more recent visit to the same route.
function preference(key, validate) {
  if (!validate) return;
  try {
    const value = JSON.parse(sessionStorage.getItem("archive.ui." + key));
    if (validate(value)) return value;
  } catch {
    // Storage may be blocked, full or left over from a different version.
  }
}

export function useViewState(
  key,
  fallback,
  validate,
  { sessionOnly = false } = {},
) {
  const [value, setValue] = useState(fallback);
  const [bound, bind] = useState(null);
  useLayoutEffect(() => {
    const view = sessionOnly ? null : enterView();
    setValue(view?.fields.get(key) ?? preference(key, validate) ?? fallback);
    bind({ view, key });
  }, [key, fallback, validate, sessionOnly]);
  useLayoutEffect(() => {
    if (bound?.key !== key) return;
    bound.view?.fields.set(key, value);
    if (!validate?.(value)) return;
    try {
      sessionStorage.setItem("archive.ui." + key, JSON.stringify(value));
    } catch {
      // Back/forward still works in this document without sessionStorage.
    }
  }, [key, bound, value, validate]);
  return [value, setValue, bound?.key === key];
}

export function useReadingHistory(scope) {
  useLayoutEffect(() => {
    const view = enterView();
    const main = document.getElementById("reading");
    const y = view.y;
    let restoring = y > 0;
    let frame, observer, timeout;
    function finish() {
      restoring = false;
      observer?.disconnect();
      cancelAnimationFrame(frame);
      clearTimeout(timeout);
    }
    function restore() {
      if (!restoring) return;
      const row = view.anchor && main?.querySelector(
        '[data-reading-item="' + CSS.escape(view.anchor.id) + '"]',
      );
      // New entries may have appeared above the item while reading its profile.
      const position = row
        ? window.scrollY + row.getBoundingClientRect().top - view.anchor.offset
        : y;
      window.scrollTo({ top: position, behavior: "instant" });
      if (window.scrollY >= position - 1) finish();
    }
    function save(event) {
      if (restoring || history.state?.archiveView !== view.key) return;
      if (view.y !== window.scrollY) view.anchor = null;
      view.y = window.scrollY;
      if (event.type !== "click") return;
      const row = event.target.closest?.("[data-reading-item]");
      view.anchor = row
        ? { id: row.dataset.readingItem, offset: row.getBoundingClientRect().top }
        : null;
    }
    // The browser may try to restore before the asynchronous list exists.
    // Retry only while the list grows. Any user input immediately takes over.
    const inputs = ["pointerdown", "touchstart", "wheel", "keydown"];
    if (restoring) {
      observer = new ResizeObserver(restore);
      if (main) observer.observe(main);
      frame = requestAnimationFrame(restore);
      timeout = setTimeout(finish, 8000);
      for (const type of inputs)
        window.addEventListener(type, finish, { once: true, passive: true });
    }
    window.addEventListener("scroll", save, { passive: true });
    window.addEventListener("click", save, true);
    return () => {
      finish();
      window.removeEventListener("scroll", save);
      window.removeEventListener("click", save, true);
      for (const type of inputs) window.removeEventListener(type, finish);
    };
  }, [scope]);
}
