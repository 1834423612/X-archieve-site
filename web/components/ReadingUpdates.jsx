"use client";

import { useEffect, useState } from "react";
import Icon from "./Icon";
import { Avatar } from "./Shared";
import { profileStart } from "./reading-position";

export default function ReadingUpdates({
  resource: { notice, accept, path },
  home,
  profile,
}) {
  const [scrolled, setScrolled] = useState(false);
  useEffect(() => {
    if (!notice) return;
    const update = () => setScrolled(scrollY > 60);
    update();
    window.addEventListener("scroll", update, { passive: true });
    return () => window.removeEventListener("scroll", update);
  }, [notice]);
  if (!notice) return null;
  const { label, authors } = notice;
  return (
    <div
      className={
        "pointer-events-none z-20 flex h-0 justify-center " +
        (home
          ? "sticky top-[119px] min-[680px]:top-[68px]"
          : path === "/accounts"
            ? "sticky top-[182px]"
            : profile
              ? "fixed top-[calc(118px+env(safe-area-inset-top))] w-full max-w-[598px]"
              : "sticky top-[65px]")
      }
      role="status"
    >
      <button
        type="button"
        className="reading-updates pointer-events-auto flex h-10 shrink-0 items-center justify-center gap-2 rounded-full bg-accent px-4 text-[15px] leading-none font-semibold text-white shadow-[0_3px_14px_rgba(0,0,0,.18)] transition-colors hover:brightness-95 min-[680px]:h-9 min-[680px]:border min-[680px]:border-outline/60 min-[680px]:bg-canvas min-[680px]:text-content"
        aria-label={label}
        title={label}
        onClick={() => accept(profile ? profileStart() : 0)}
      >
        <span
          className={
            scrolled
              ? "flex text-white min-[680px]:text-secondary"
              : "flex min-[680px]:hidden"
          }
        >
          <span className="min-[680px]:hidden">
            <Icon icon="lucide:arrow-up" size={17} strokeWidth={2.5} />
          </span>
          <span className="max-[679px]:hidden">
            <Icon icon="lucide:chevron-up" size={19} />
          </span>
        </span>
        {authors.length > 0 && (
          <span className="isolate flex -space-x-2.5" aria-hidden="true">
            {authors.map((author, index) => (
              <span
                key={author.id || author.handle || index}
                data-new-author=""
                className="relative rounded-full ring-2 ring-accent min-[680px]:ring-canvas [&>span]:size-7 [&>span]:text-xs min-[680px]:[&>span]:size-6"
                style={{ zIndex: 3 - index }}
              >
                <Avatar author={author} small />
              </span>
            ))}
          </span>
        )}
        <span className={authors.length ? "max-[679px]:sr-only" : ""}>
          {label}
        </span>
      </button>
    </div>
  );
}
