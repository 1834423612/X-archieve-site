"use client";

import { useLayoutEffect, useRef } from "react";
import { useRouter } from "next/navigation";
import { enterView } from "./reading-position";

const ease = "cubic-bezier(.2,.78,.26,1)";
const ignore =
  "dialog,button,input,select,textarea,video,[role=slider],[contenteditable=true],[data-count],[aria-label=帖子媒体]";
let lastView, postOrigin;
const expanding = new WeakMap();

// Capture viewport coordinates before the list unmounts. They never belong
// to the URL or history, especially when visiting the same post twice.
export function rememberPostOrigin(card, href) {
  const { top, bottom } = card.getBoundingClientRect();
  postOrigin = {
    href,
    from: history.state?.archiveView,
    top: Math.max(0, top),
    bottom: Math.min(innerHeight, bottom),
  };
}

function unfold(main, origin) {
  // Only the mask moves over the thread. Transforming the whole page also
  // shifts scrollIntoView and all reply anchors during a fast navigation.
  const box = main.getBoundingClientRect();
  const top = Math.max(0, origin.top - box.top);
  const bottom = Math.max(top + 1, origin.bottom - box.top);
  const motion = main.animate(
    [
      {
        clipPath: `inset(${top}px 2% calc(100% - ${bottom}px) 2% round 16px)`,
        opacity: 0.65,
      },
      { clipPath: "inset(0px 0% 0px 0% round 0px)", opacity: 1 },
    ],
    { duration: 245, easing: ease },
  );
  expanding.set(main, { motion, top });
  return motion;
}

// The post can arrive after its skeleton. Join the in-flight reveal exactly
// where it is, or leave the final position alone if the reveal has finished.
export function revealPost(hasParent) {
  const post = document.getElementById("focused-post");
  const main = post?.closest("main");
  const pending = expanding.get(main);
  if (!pending) return;
  expanding.delete(main);
  const { motion, top } = pending;
  if (hasParent) return motion.cancel();
  if (motion.playState === "finished" || motion.playState === "idle") return;
  const card = post.animate(
    [
      { transform: `translateY(${top}px)`, zIndex: 1 },
      { transform: "translateY(0)", zIndex: 1 },
    ],
    { duration: 245, easing: ease },
  );
  card.currentTime = motion.currentTime;
  return () => card.cancel();
}

// Keep the bottom navigation still. Only the reading column moves, and its
// transform is released after each animation so sticky menus remain usable.
export function useReaderMotion(scope, canGoBack) {
  const layer = useRef(null);
  const router = useRouter();
  useLayoutEffect(() => {
    const el = layer.current;
    const mobile = matchMedia("(max-width: 679px)");
    const reduced = matchMedia("(prefers-reduced-motion: reduce)");
    const view = enterView();
    const from = lastView;
    lastView = view;
    const origin = postOrigin;
    postOrigin = null;
    const returning = from?.previous === view.key;
    const nativeEdge =
      /iPhone|iPad|iPod/.test(navigator.userAgent) ||
      (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    let animation,
      start,
      committing = 0;
    function settle(distance, duration, opacity = 1) {
      animation?.cancel();
      if (reduced.matches || !el.animate) return;
      animation = el.animate(
        [
          { transform: "translateX(" + distance + "px)", opacity },
          { transform: "translateX(0)", opacity: 1 },
        ],
        { duration, easing: ease },
      );
    }
    const sameProfile =
      view.profileRoot && view.profileRoot === from?.profileRoot;
    if (from && from !== view && !sameProfile && !(nativeEdge && returning)) {
      // Never move a list's hit area during navigation. A quick repeat tap
      // on its left padding used to land outside the card or on the avatar.
      if (
        !returning &&
        !reduced.matches &&
        origin?.from === from.key &&
        origin.href === location.pathname + location.search &&
        origin.bottom > origin.top &&
        el.animate
      )
        animation = unfold(el.querySelector("main"), origin);
      else if (!reduced.matches)
        animation = el.animate?.([{ opacity: 0.86 }, { opacity: 1 }], {
          duration: 135,
        });
    }
    // Safari already owns its interactive history gesture. Never navigate a
    // second time after WebKit has started popping the previous entry.
    if (!scope || nativeEdge) return () => animation?.cancel();

    function reset() {
      delete el.dataset.backDrag;
      el.style.removeProperty("transform");
    }
    function cancel() {
      const dx = start?.distance;
      start = null;
      reset();
      if (dx) settle(dx, 165);
    }
    function begin(event) {
      if (start || event.touches.length !== 1) return cancel();
      const { clientX: x, clientY: y } = event.touches[0];
      if (
        committing ||
        x > 30 ||
        !mobile.matches ||
        event.defaultPrevented ||
        !canGoBack() ||
        document.querySelector("dialog[open]") ||
        event.target.closest(ignore) ||
        window.getSelection()?.toString()
      )
        return;
      start = {
        x,
        y,
        time: event.timeStamp,
        distance: 0,
        scrollY: window.scrollY,
        cancelable: event.cancelable,
      };
    }
    function move(event) {
      if (!start) return;
      // Chromium may deliver an entirely non-cancelable edge swipe directly
      // after a fling. Only accept it if the page has stayed vertically still.
      if (
        event.touches.length !== 1 ||
        (!event.cancelable &&
          (start.cancelable || window.scrollY !== start.scrollY))
      )
        return cancel();
      const dx = event.touches[0].clientX - start.x;
      const dy = Math.abs(event.touches[0].clientY - start.y);
      if (!start.distance && Math.max(Math.abs(dx), dy) < 8) return;
      if (dx <= 0 || dy * 1.4 > dx || window.getSelection()?.toString())
        return cancel();
      if (event.cancelable) event.preventDefault();
      animation?.cancel();
      start.distance = Math.min(dx, el.clientWidth);
      if (reduced.matches) return;
      el.dataset.backDrag = "";
      el.style.transform = "translateX(" + start.distance + "px)";
    }
    function end(event) {
      if (!start) return;
      const dx = start.distance;
      const quick =
        dx >= 68 && dx / Math.max(1, event.timeStamp - start.time) > 0.6;
      if (
        (!quick && dx < el.clientWidth * 0.32) ||
        (!start.cancelable && window.scrollY !== start.scrollY) ||
        !dx ||
        event.touches.length ||
        !canGoBack() ||
        document.querySelector("dialog[open]")
      )
        return cancel();
      if (event.cancelable) event.preventDefault();
      committing = dx;
      start = null;
      router.back();
    }
    const controller = new AbortController();
    const { signal } = controller;
    el.addEventListener("touchstart", begin, { passive: true, signal });
    el.addEventListener("touchmove", move, { passive: false, signal });
    el.addEventListener("touchend", end, { signal });
    el.addEventListener("touchcancel", cancel, { signal });
    // Local filters pop without unmounting the column. Release the drag in
    // that case as well, so the next gesture can leave the activity.
    window.addEventListener(
      "popstate",
      (event) => {
        if (!committing || event.state?.archiveView !== view.key) return;
        reset();
        settle(committing, 160);
        committing = 0;
      },
      { signal },
    );
    window.addEventListener("blur", cancel, { signal });
    return () => {
      controller.abort();
      animation?.cancel();
      reset();
    };
  }, [scope, canGoBack, router]);
  return layer;
}
