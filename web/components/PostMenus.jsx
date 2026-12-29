"use client";

import Link from "next/link";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import Icon from "./Icon";
import { useSession } from "./SessionGate";
import PersonalDelete from "./PersonalDelete";
import { useInlineCleanup } from "./InlineCleanup";
import { mutate } from "./client";
import { iconButton } from "./styles";

export const actionIcon =
  "inline-flex size-9 shrink-0 items-center justify-center rounded-full transition-colors duration-200 hover:bg-accent/10 hover:text-accent focus-visible:bg-accent/10 focus-visible:text-accent aria-expanded:bg-accent/10 aria-expanded:text-accent";
export const menuItem =
  "flex min-h-12 w-full items-center gap-3 px-4 py-3 text-left text-[15px] leading-5 font-bold transition-colors duration-200 hover:bg-hover focus-visible:-outline-offset-2 sm:min-h-11";

// Keep desktop menus inside the viewport. Phones use a bottom sheet instead.
export function PostPopover({
  name,
  label,
  trigger,
  triggerClass,
  children,
  preview = false,
  onOpen,
}) {
  const target = useRef(null);
  const panel = useRef(null);
  const timer = useRef(null);
  const [mode, setMode] = useState(null);
  const close = () => {
    clearTimeout(timer.current);
    if (panel.current?.querySelector("dialog[open]")) return;
    panel.current?.close();
    setMode(null);
  };
  useEffect(() => () => clearTimeout(timer.current), []);
  useEffect(() => {
    if (!mode) return;
    const dismiss = (event) => {
      if (
        event.key === "Escape" &&
        mode === "preview" &&
        !panel.current?.querySelector("dialog[open]")
      ) {
        event.preventDefault();
        close();
      }
    };
    const outside = (event) => {
      if (
        !panel.current?.contains(event.target) &&
        !target.current?.contains(event.target)
      )
        close();
    };
    window.addEventListener("resize", close);
    const scrolled = (e) => {
      if (!panel.current?.contains(e.target)) close();
    };
    if (mode === "preview") document.addEventListener("scroll", scrolled, true);
    document.addEventListener("keydown", dismiss);
    document.addEventListener("pointerdown", outside);
    return () => {
      window.removeEventListener("resize", close);
      document.removeEventListener("scroll", scrolled, true);
      document.removeEventListener("keydown", dismiss);
      document.removeEventListener("pointerdown", outside);
    };
  }, [mode]);

  function open(next) {
    clearTimeout(timer.current);
    onOpen?.();
    setMode(next);
  }
  useLayoutEffect(() => {
    if (!mode) return;
    const el = panel.current;
    if (el.open) el.close();
    if (mode === "pinned") {
      el.showModal();
      if (preview)
        el.querySelector("[data-profile-action]")?.focus({
          preventScroll: true,
        });
    }
    // show() runs dialog focusing steps even when inert. A mouse preview
    // must leave the reader's caret or keyboard focus exactly where it was.
    else el.open = true;
    // Clipboard fallback, retry messages and an author preview can resize an
    // open panel. Keep the edge nearest the trigger attached to it.
    function position() {
      const anchor = target.current?.getBoundingClientRect();
      if (!anchor || !el.open) return;
      const width = el.offsetWidth;
      const x = preview
        ? anchor.left + (anchor.width - width) / 2
        : anchor.right - width;
      // Keep the trigger visible on both sides. A menu that covers its own
      // button makes the first choice look like a second, displaced trigger.
      const gap = preview ? 10 : 4;
      const y = anchor.bottom + gap;
      const roomAbove = anchor.top - gap - 8;
      const roomBelow = innerHeight - y - 8;
      const up =
        roomAbove > roomBelow && roomBelow < (preview ? 440 : el.scrollHeight);
      if (matchMedia("(min-width: 640px)").matches)
        el.style.maxHeight = Math.max(48, up ? roomAbove : roomBelow) + "px";
      const height = el.offsetHeight;
      const above = anchor.top - height - gap;
      el.style.setProperty(
        "--menu-start",
        up ? "inset(100% 0 0)" : "inset(0 0 100%)",
      );
      el.style.setProperty(
        "--menu-x",
        Math.max(
          8,
          Math.min(document.documentElement.clientWidth - width - 8, x),
        ) + "px",
      );
      el.style.setProperty(
        "--menu-y",
        Math.max(8, Math.min(innerHeight - height - 8, up ? above : y)) + "px",
      );
    }
    position();
    const resize = new ResizeObserver(position);
    resize.observe(el);
    return () => resize.disconnect();
  }, [mode, preview]);
  function leave() {
    clearTimeout(timer.current);
    if (mode === "preview") timer.current = setTimeout(close, 200);
  }
  const anchor = {
    ref: target,
    "aria-haspopup": "dialog",
    "aria-expanded": !!mode,
    onPointerEnter(event) {
      clearTimeout(timer.current);
      if (
        preview &&
        !mode &&
        event.pointerType === "mouse" &&
        matchMedia("(min-width: 640px) and (any-hover: hover)").matches
      )
        timer.current = setTimeout(() => open("preview"), 350);
    },
    onPointerLeave: leave,
    onPointerCancel: leave,
    onKeyDown(event) {
      if (!preview || event.key !== "ArrowDown") return;
      event.preventDefault();
      open("pinned");
    },
  };
  const popup = mode && (
    <dialog
      ref={panel}
      aria-label={name}
      onClose={(event) => {
        if (!event.currentTarget.open) setMode(null);
      }}
      onPointerEnter={() => clearTimeout(timer.current)}
      onPointerLeave={leave}
      onClick={(e) => {
        e.stopPropagation();
        if (e.target !== panel.current) return;
        const b = e.currentTarget.getBoundingClientRect();
        if (
          e.clientX < b.left ||
          e.clientX > b.right ||
          e.clientY < b.top ||
          e.clientY > b.bottom
        )
          close();
      }}
      className={
        "archive-popover fixed inset-x-0 top-auto bottom-0 z-40 m-0 max-h-[85dvh] w-full max-w-full cursor-auto overflow-y-auto overscroll-contain rounded-t-2xl bg-canvas pb-[env(safe-area-inset-bottom)] text-left text-[15px] leading-5 font-normal text-content shadow-[0_0_15px_rgb(101_119_134/0.2),0_0_3px_1px_rgb(101_119_134/0.15)] sm:inset-auto sm:top-(--menu-y) sm:left-(--menu-x) sm:pb-0 sm:backdrop:bg-transparent " +
        (preview
          ? "z-[70]! border border-outline/80 sm:w-[324px] sm:rounded-2xl sm:shadow-[0_8px_28px_rgb(0_0_0/0.13)]"
          : "sm:w-max sm:min-w-[165px] sm:max-w-[320px] sm:rounded-xl")
      }
    >
      <div className="flex items-center justify-between gap-3 px-4 py-2 sm:hidden">
        <h2 className="font-bold">{name}</h2>
        <button
          type="button"
          className={iconButton}
          aria-label={"关闭" + (name === "分享帖子" ? "分享" : name)}
          onClick={close}
        >
          <Icon icon="lucide:x" size={18} />
        </button>
      </div>
      {children(close)}
    </dialog>
  );
  return (
    <>
      {typeof trigger === "function" ? (
        trigger(anchor)
      ) : (
        <button
          {...anchor}
          className={triggerClass}
          aria-label={label}
          title={preview ? undefined : label}
          type="button"
          onClick={() => open("pinned")}
        >
          {trigger}
        </button>
      )}
      {popup && preview
        ? createPortal(
            popup,
            target.current?.closest("dialog[open]") || document.body,
          )
        : popup}
    </>
  );
}

function Recapture({ id }) {
  const [result, setResult] = useState(null);
  const [busy, setBusy] = useState(false);
  async function capture() {
    if (busy) return;
    setBusy(true);
    try {
      const r = await mutate("/crawl", "POST", {
        text: "https://x.com/i/web/status/" + id,
        refresh: true,
      });
      setResult({
        message: r.queued
          ? "已加入抓取队列"
          : r.excluded
            ? "此帖已排除"
            : "已有任务，请在抓取管理中查看",
      });
    } catch (e) {
      setResult({ error: e.message });
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      {result?.message ? (
        <Link className={menuItem + " text-link"} href="/crawl">
          <Icon icon="lucide:list-checks" />
          <span role="status">{result.message}</span>
        </Link>
      ) : (
        <button className={menuItem} disabled={busy} onClick={capture}>
          <Icon icon="lucide:refresh-cw" size={20} />
          {busy ? "正在排队…" : "更新归档快照"}
        </button>
      )}
      {result?.error && (
        <p role="alert" className="px-4 pb-2 text-sm text-danger">
          {result.error}
        </p>
      )}
    </>
  );
}

export function PostMenu({ post, detail }) {
  const { admin } = useSession();
  const { id } = post;
  const cleanup = useInlineCleanup();
  const target = "/posts/" + encodeURIComponent(id);
  return (
    <PostPopover
      name="帖子操作"
      label="更多帖子操作"
      triggerClass={actionIcon + " -my-2 -mr-2"}
      trigger={<Icon icon="lucide:ellipsis" size={19} />}
    >
      {(close) => (
        <>
          {!detail && (
            <Link className={menuItem} href={target} onClick={close}>
              <Icon icon="lucide:arrow-up-right" />
              打开帖子
            </Link>
          )}
          <Link
            className={menuItem}
            onClick={() => {
              close();
              if (detail) {
                const history = document.getElementById("versions");
                if (history) history.open = true;
              }
            }}
            href={target + "#versions"}
          >
            <Icon icon="lucide:history" />
            查看历史版本
          </Link>
          {admin && /^\d+$/.test(id) && <Recapture id={id} />}
          {!admin && (
            <PersonalDelete post={post} className={menuItem + " text-danger"} />
          )}
          {cleanup && (
            <>
              <button
                type="button"
                className={menuItem}
                onClick={() => {
                  close();
                  cleanup.toggle(post);
                }}
              >
                <Icon icon="lucide:list-checks" />
                {cleanup.active
                  ? cleanup.has(id)
                    ? "移出多选"
                    : "加入多选"
                  : "多选帖子"}
              </button>
              {!cleanup.active && (
                <button
                  type="button"
                  className={menuItem + " text-danger"}
                  onClick={() => {
                    close();
                    cleanup.review(post);
                  }}
                >
                  <Icon icon="lucide:trash-2" />
                  删除这条帖子
                </button>
              )}
            </>
          )}
        </>
      )}
    </PostPopover>
  );
}
