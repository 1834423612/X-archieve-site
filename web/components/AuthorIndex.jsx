"use client";

import { useEffect, useRef, useState } from "react";

// A single focus target keeps the entire index usable with the keyboard,
// even when the viewport can only fit a few pixels per letter.
export default function AuthorIndex({ letters, headings }) {
  const [current, setCurrent] = useState(0);
  const [dragging, setDragging] = useState(false);
  const [stride, setStride] = useState(1);
  const track = useRef(null);
  const drag = useRef(null);
  const last = letters.length - 1;
  const index = Math.min(current, last);

  useEffect(() => {
    let frame;
    function update() {
      frame = null;
      if (drag.current || !headings.current[0]) return;
      if (
        window.scrollY > 0 &&
        window.scrollY + innerHeight >=
          document.documentElement.scrollHeight - 1
      ) {
        setCurrent(last);
        return;
      }
      const top = parseFloat(
        getComputedStyle(headings.current[0]).scrollMarginTop,
      );
      let low = 0;
      let high = last;
      while (low < high) {
        const mid = Math.ceil((low + high) / 2);
        if (headings.current[mid].getBoundingClientRect().top <= top + 1)
          low = mid;
        else high = mid - 1;
      }
      setCurrent(low);
    }
    function sync() {
      frame ??= requestAnimationFrame(update);
    }
    // In landscape, leave fewer labels visible. Every slot remains reachable
    // by dragging and displays its full-sized letter under the pointer.
    const observer = new ResizeObserver(([{ contentRect }]) => {
      setStride(
        Math.max(1, Math.ceil((letters.length * 14) / contentRect.height)),
      );
    });
    const el = track.current;
    const viewport = window.visualViewport;
    const resize = () => {
      el.style.setProperty(
        "--index-viewport",
        (viewport?.height ?? innerHeight) + "px",
      );
    };
    resize();
    viewport?.addEventListener("resize", resize);
    observer.observe(el);
    sync();
    window.addEventListener("scroll", sync, { passive: true });
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      viewport?.removeEventListener("resize", resize);
      window.removeEventListener("scroll", sync);
    };
  }, [letters, headings, last]);

  function jump(next) {
    const i = Math.min(last, Math.max(0, next));
    if (drag.current?.index === i) return;
    if (drag.current) drag.current.index = i;
    setCurrent(i);
    headings.current[i]?.scrollIntoView({
      block: "start",
      behavior: "instant",
    });
  }

  function move(event) {
    const bounds = drag.current;
    if (event.pointerId !== bounds?.id) return;
    jump(
      Math.floor(
        ((event.clientY - bounds.top) / bounds.height) * letters.length,
      ),
    );
  }

  return (
    <div
      ref={track}
      role="slider"
      tabIndex={0}
      aria-label="按用户名首字母定位"
      aria-orientation="vertical"
      aria-valuemin={1}
      aria-valuemax={letters.length}
      aria-valuenow={index + 1}
      aria-valuetext={letters[index]}
      className="sticky top-[180px] z-10 flex w-8 cursor-pointer touch-none flex-col self-start rounded-full text-[12px] leading-none font-bold text-link select-none focus-visible:outline-2 focus-visible:outline-accent"
      style={{
        height: `min(${letters.length * 26}px, max(80px, var(--index-viewport, 100dvh) - 270px - env(safe-area-inset-bottom)))`,
      }}
      onKeyDown={(event) => {
        if (event.ctrlKey || event.altKey || event.metaKey) return;
        const next =
          { ArrowUp: index - 1, ArrowDown: index + 1, Home: 0, End: last }[
            event.key
          ] ?? letters.indexOf(event.key.toUpperCase());
        if (next < 0 && event.key !== "ArrowUp") return;
        event.preventDefault();
        jump(next);
      }}
      onPointerDown={(event) => {
        if (!event.isPrimary || event.button !== 0) return;
        const el = event.currentTarget;
        const { top, height } = el.getBoundingClientRect();
        drag.current = { id: event.pointerId, top, height };
        el.setPointerCapture(event.pointerId);
        setDragging(true);
        move(event);
      }}
      onPointerMove={move}
      onLostPointerCapture={() => {
        drag.current = null;
        setDragging(false);
      }}
    >
      {letters.map((letter, i) => (
        <span
          key={letter}
          aria-hidden="true"
          className="relative grid min-h-0 flex-1 place-items-center"
        >
          {(i === index ||
            (i % stride === 0 && Math.abs(i - index) >= stride)) && (
            <span
              className={
                i === index
                  ? "rounded-full bg-accent px-1.5 py-0.5 text-white"
                  : ""
              }
            >
              {letter}
            </span>
          )}
          {dragging && i === index && (
            <span className="pointer-events-none absolute right-full grid size-12 place-items-center rounded-full bg-content text-2xl text-canvas shadow-lg">
              {letter}
            </span>
          )}
        </span>
      ))}
    </div>
  );
}
