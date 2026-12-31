"use client";

import { useLayoutEffect, useRef } from "react";

const timing = { duration: 235, easing: "cubic-bezier(.2,.78,.26,1)" };

// A transformed list shifts the hit boxes too. Keep the card, avatar rail
// and sticky controls fixed and slide only the visible content. Skip deep
// offscreen pages when revisiting a tab with a saved reading position.
function visibleContent(feed) {
  const rows = feed.querySelector("[data-feed-rows]")?.children;
  if (!rows?.length) return Array.from(feed.children);
  let low = 0,
    high = rows.length;
  while (low < high) {
    const mid = (low + high) >>> 1;
    if (rows[mid].getBoundingClientRect().bottom < 0) low = mid + 1;
    else high = mid;
  }
  const nodes = [];
  for (let i = low; i < rows.length; i++) {
    if (rows[i].getBoundingClientRect().top >= innerHeight) break;
    const body = rows[i].querySelector("[data-post-body], [data-count]");
    if (body) nodes.push(body);
  }
  return nodes;
}

// The header and scroll container stay put. Only adjacent lists and the tab
// underline move. Both taps and gestures navigate via the original tab link.
export function useProfileMotion(active) {
  const nav = useRef(null);
  const previous = useRef(null);
  useLayoutEffect(() => {
    if (!active) return;
    const bar = nav.current;
    const main = bar.closest("main");
    const feed = main?.querySelector("[data-profile-feed]");
    const line = bar.querySelector(".tab-line");
    if (!feed || !line) return;
    const reduced = matchMedia("(prefers-reduced-motion: reduce)");
    const index = Array.from(bar.children).findIndex((el) =>
      el.hasAttribute("aria-current"),
    );
    const from = previous.current;
    const left = line.getBoundingClientRect().left;
    previous.current = { index, left };
    let incoming, underline, frame, drag;
    const slides = [];
    if (from && index !== from.index && !reduced.matches) {
      const delta =
        Math.sign(index - from.index) * Math.min(32, bar.clientWidth * 0.075);
      incoming = feed.animate([{ opacity: 0.45 }, { opacity: 1 }], timing);
      frame = requestAnimationFrame(() => {
        for (const el of visibleContent(feed)) {
          slides.push(
            el.animate(
              [
                { transform: `translateX(${delta}px)` },
                { transform: "translateX(0)" },
              ],
              timing,
            ),
          );
        }
      });
      underline = line.animate(
        [
          { transform: `translateX(${from.left - left}px)` },
          { transform: "translateX(0)" },
        ],
        timing,
      );
    }

    function cancel() {
      drag = null;
    }
    function start(e) {
      cancel();
      const target = e.target;
      if (
        e.touches.length !== 1 ||
        e.defaultPrevented ||
        (!bar.contains(target) &&
          (!feed.contains(target) ||
            target.closest(
              "[data-selecting],a,button,input,select,textarea,dialog,video,[data-count],[role=slider],[contenteditable=true]",
            ))) ||
        document.querySelector("dialog[open]") ||
        window.getSelection()?.toString()
      )
        return;
      const { clientX: x, clientY: y } = e.touches[0];
      // Reserve both screen edges for history, including native Safari back.
      if (x > 32 && x < innerWidth - 32) drag = { x, y, scroll: scrollY };
    }
    function move(e) {
      if (!drag) return;
      if (e.touches.length !== 1 || Math.abs(scrollY - drag.scroll) > 3)
        return cancel();
      const dx = e.touches[0].clientX - drag.x;
      const dy = e.touches[0].clientY - drag.y;
      if (Math.max(Math.abs(dx), Math.abs(dy)) < 9) return;
      if (Math.abs(dx) < 1.6 * Math.abs(dy)) return cancel();
      if (e.cancelable) e.preventDefault();
      drag.horizontal = true;
    }
    function end(e) {
      const origin = drag;
      cancel();
      if (
        !origin?.horizontal ||
        e.touches.length ||
        !e.changedTouches.length ||
        Math.abs(scrollY - origin.scroll) > 3 ||
        window.getSelection()?.toString()
      )
        return;
      const dx = e.changedTouches[0].clientX - origin.x;
      if (Math.abs(dx) < Math.min(72, bar.clientWidth * 0.16)) return;
      if (e.cancelable) e.preventDefault();
      bar.children[index - Math.sign(dx)]?.click();
    }
    const controller = new AbortController();
    const { signal } = controller;
    main.addEventListener("touchstart", start, { passive: true, signal });
    main.addEventListener("touchmove", move, { passive: false, signal });
    main.addEventListener("touchend", end, { signal });
    main.addEventListener("touchcancel", cancel, { signal });
    return () => {
      controller.abort();
      cancelAnimationFrame(frame);
      slides.forEach((animation) => animation.cancel());
      incoming?.cancel();
      underline?.cancel();
    };
  }, [active]);
  return nav;
}
