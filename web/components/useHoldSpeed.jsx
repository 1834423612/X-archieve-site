import { useLayoutEffect, useRef, useState } from "react";
import Icon from "./Icon";

// A hold owns the pointer only after the delay. A swipe or pinch before
// then belongs to the gallery. A lock lasts only for this expanded player.
export function useHoldSpeed(video, expanded, cancelTap) {
  const [badge, setBadge] = useState(null);
  const release = useRef(null);
  const cancel = useRef(cancelTap);
  useLayoutEffect(() => { cancel.current = cancelTap; });
  useLayoutEffect(() => {
    if (!expanded) return;
    const v = video.current;
    const controller = new AbortController();
    const { signal } = controller;
    let press, saved, locked = false, suppress = false;
    function show() {
      setBadge(press?.active ? { locked, distance: press.distance } : locked ? { locked } : null);
    }
    function restore() {
      if (saved != null && v.playbackRate === 2) v.playbackRate = saved;
      saved = undefined;
      locked = false;
    }
    function finish(commit = false) {
      if (!press) return;
      const { id, timer, active, distance } = press;
      clearTimeout(timer);
      press = null;
      if (!active) return;
      if (v.hasPointerCapture(id)) v.releasePointerCapture(id);
      if (commit && distance === 1) locked = !locked;
      if (!locked) restore();
      show();
    }
    function reset() {
      finish();
      restore();
      setBadge(null);
    }
    function start(e) {
      if (press) {
        finish();
        return;
      }
      suppress = false;
      if (!e.isPrimary || e.button !== 0 || e.target !== v || v.paused || v.ended ||
          v.closest("[data-video-split]") || v.parentElement.querySelector("[data-rates]") ||
          window.visualViewport?.scale > 1.01 ||
          (e.pointerType === "touch" && (e.clientX < 24 || innerWidth - e.clientX < 24))) return;
      const id = e.pointerId;
      press = { id, x: e.clientX, y: e.clientY, distance: 0 };
      press.timer = setTimeout(() => {
        if (v.paused || document.hidden || window.visualViewport?.scale > 1.01) return finish();
        try { v.setPointerCapture(id); } catch { return finish(); }
        press.active = suppress = true;
        cancel.current();
        v.dispatchEvent(new CustomEvent("archive:hold-speed", { bubbles: true }));
        if (!locked) saved = v.playbackRate;
        v.playbackRate = 2;
        show();
      }, 360);
    }
    function move(e) {
      if (press?.id !== e.pointerId) return;
      const dy = e.clientY - press.y;
      if (!press.active) {
        if (Math.hypot(e.clientX - press.x, dy) > 8) finish();
        return;
      }
      const length = Math.min(96, Math.max(54, v.clientHeight * 0.12));
      const progress = Math.max(0, Math.min(1, dy / length));
      if (progress === press.distance) return;
      press.distance = progress;
      show();
    }
    function end(e) {
      if (press?.id === e.pointerId) finish(e.type === "pointerup");
    }
    function clear() { finish(); }
    function click(e) {
      if (!suppress || !e.detail) return;
      suppress = false;
      e.preventDefault();
      e.stopPropagation();
    }
    function rateChanged() {
      // The user may change the rate through the player or native controls.
      if (saved != null && v.playbackRate !== 2) reset();
    }
    release.current = reset;
    document.addEventListener("pointerdown", start, { signal });
    document.addEventListener("pointermove", move, { signal, passive: true });
    for (const event of ["pointerup", "pointercancel", "lostpointercapture"])
      document.addEventListener(event, end, { signal });
    for (const event of ["pause", "ended", "error"])
      v.addEventListener(event, clear, { signal });
    v.addEventListener("click", click, { signal, capture: true });
    v.addEventListener("ratechange", rateChanged, { signal });
    document.addEventListener("visibilitychange", clear, { signal });
    window.addEventListener("blur", clear, { signal });
    return () => {
      controller.abort();
      release.current = null;
      reset();
    };
  }, [video, expanded]);

  if (!expanded || !badge) return null;
  const { locked, distance } = badge;
  const base = "absolute top-[calc(14px+env(safe-area-inset-top))] left-1/2 z-20 flex -translate-x-1/2 flex-col items-center text-white";
  if (distance == null) return (
    <button type="button" aria-label="解除 2 倍速锁定" className={base} onClick={() => release.current?.()}>
      <span className="flex h-10 items-center gap-1.5 rounded-full bg-[#202b35]/95 px-4 text-lg font-bold">
        <Icon icon="lucide:lock-keyhole" size={16} />2x
      </span>
    </button>
  );
  return (
    <div role="status" className={base + " pointer-events-none"}>
      <div className="relative grid size-10 place-items-center rounded-full bg-[#202b35]/95 text-lg font-bold">
        2x
        <svg viewBox="0 0 44 44" aria-hidden="true" className="absolute -inset-0.5 size-11 -rotate-90">
          <circle data-hold-ring cx="22" cy="22" r="20" fill="none" stroke="currentColor"
            strokeWidth={1 + 2.5 * distance} pathLength="1" strokeDasharray="1" strokeDashoffset={1 - distance} />
        </svg>
      </div>
      {(distance === 0 || distance === 1) && (
        <span className="mt-4 rounded-full bg-[#202b35]/95 px-4 py-2.5 text-[15px] font-semibold whitespace-nowrap">
          {distance === 1 ? (locked ? "松开解锁" : "松开锁定") : (locked ? "向下滑动解锁" : "向下滑动锁定")}
        </span>
      )}
    </div>
  );
}
