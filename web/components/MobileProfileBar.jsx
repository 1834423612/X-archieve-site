"use client";

import Link from "next/link";
import { useLayoutEffect, useRef, useState } from "react";
import { localMedia, queryPath } from "./client";
import Icon from "./Icon";
import { AuthorName } from "./Shared";

const clamp = (value) => Math.max(0, Math.min(1, value));

// Use the real title and action positions. Long names, large system fonts
// and restoring an already-scrolled profile all change these thresholds.
export function useProfileDock(id) {
  const profile = useRef(null);
  const [dock, setDock] = useState(null);
  useLayoutEffect(() => {
    const region = profile.current;
    const bar = document.getElementById("mobile-profile-bar");
    if (!region || !bar) return;
    const title = region.querySelector("h1");
    const cover = region.querySelector("[data-profile-cover]");
    const slot = bar.querySelector("[data-sync-slot]");
    const actions = region.querySelector("[data-sync-anchor]");
    const tabs = document.querySelector("[data-profile-tabs]");
    const reduced = matchMedia("(prefers-reduced-motion: reduce)");
    let frame, lastDock;
    function update() {
      frame = 0;
      const height = bar.offsetHeight;
      if (!height) {
        if (lastDock !== null) setDock(null);
        lastDock = null;
        return;
      }
      const name = title.getBoundingClientRect();
      const bottom = cover.getBoundingClientRect().bottom;
      const pinned = actions.getBoundingClientRect().bottom <= height;
      const progress = clamp((height - name.top) / Math.max(24, name.height));
      const shade = clamp(1 + (height - bottom) / 65);
      // Keep the controls right-aligned. On short screens only the floating
      // button yields while it would cover the tabs or the filter row.
      const capture = document.getElementById("mobile-capture");
      const filters = document.getElementById("profile-filters");
      if (capture && filters && tabs) {
        const box = capture.getBoundingClientRect();
        const overlaps =
          filters.getBoundingClientRect().bottom > box.top &&
          tabs.getBoundingClientRect().top < box.bottom;
        capture.style.visibility = overlaps ? "hidden" : "";
      }
      bar.style.setProperty(
        "--cover",
        reduced.matches ? +(shade >= 0.5) : shade,
      );
      bar.style.setProperty(
        "--name",
        reduced.matches ? +(progress >= 0.5) : progress,
      );
      bar.querySelector("[data-compact-name]").style.visibility =
        progress > 0 ? "visible" : "hidden";
      const next = pinned ? slot : null;
      if (lastDock !== next) setDock(next);
      lastDock = next;
    }
    function request() {
      if (!frame) frame = requestAnimationFrame(update);
    }
    update();
    const observer = new ResizeObserver(request);
    observer.observe(region);
    observer.observe(bar);
    window.addEventListener("resize", request);
    window.addEventListener("scroll", request, { passive: true });
    reduced.addEventListener("change", request);
    return () => {
      document.getElementById("mobile-capture")?.style.removeProperty("visibility");
      window.removeEventListener("resize", request);
      window.removeEventListener("scroll", request);
      reduced.removeEventListener("change", request);
      observer.disconnect();
      cancelAnimationFrame(frame);
    };
  }, [id]);
  return { profile, dock };
}

export default function MobileProfileBar({ author, back, drawer }) {
  const banner = localMedia(author.banner);
  return (
    <header
      id="mobile-profile-bar"
      aria-label="作者导航"
      className="sticky top-0 z-30 -mb-[calc(56px+env(safe-area-inset-top))] flex h-[calc(56px+env(safe-area-inset-top))] items-center gap-2 overflow-hidden px-4 pt-[env(safe-area-inset-top)] text-white min-[680px]:hidden [&>a]:mr-0 [&>a]:size-10 [&>a]:bg-black/50 [&>a]:text-white [&>button]:size-10 [&>button]:bg-black/50 [&>button_span]:bg-transparent"
    >
      <div
        aria-hidden="true"
        style={{ opacity: "var(--cover, 0)" }}
        className="pointer-events-none absolute inset-0 -z-10 overflow-hidden bg-[#81959f]"
      >
        {banner && (
          <img
            className="absolute -inset-5 h-[calc(100%+40px)] w-[calc(100%+40px)] max-w-none object-cover blur-xl"
            src={banner}
            alt=""
          />
        )}
        <span className="absolute inset-0 bg-linear-to-b from-black/65 to-black/60 backdrop-blur-lg" />
      </div>
      {back}
      <div
        data-compact-name
        className="invisible min-w-0 flex-1 pl-1 text-white"
        style={{
          opacity: "var(--name, 0)",
          transform: "translateY(calc((1 - var(--name, 0)) * 18px))",
        }}
      >
        <div className="truncate text-base leading-5 font-bold">
          <AuthorName author={author}>
            {author.name || author.handle}
          </AuthorName>
        </div>
        {Number.isSafeInteger(author.count) && (
          <div className="truncate text-sm leading-5 text-white/95">
            {author.count.toLocaleString("zh-CN")} 个帖子
          </div>
        )}
      </div>
      {drawer}
      <div
        data-sync-slot
        className="peer shrink-0 empty:hidden [&>*]:border-0 [&>*]:bg-white [&>*]:px-3 [&>*]:text-black"
      />
      <Link
        aria-label="搜索归档"
        href={queryPath("/search", { author: author.handle || author.id })}
        className="grid shrink-0 place-items-center rounded-full peer-not-empty:hidden"
      >
        <Icon icon="lucide:search" size={21} />
      </Link>
    </header>
  );
}
