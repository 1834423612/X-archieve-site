"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useLayoutEffect, useRef, useState } from "react";
import { useInlineCleanup } from "./InlineCleanup";
import Icon from "./Icon";
import { mutate } from "./client";
import { switchSection } from "./reading-position";
import { iconButton, primary } from "./styles";
import { useSession } from "./SessionGate";

const destinations = [
  ["", "主页", "house"],
  ["search", "探索", "search"],
  ["authors", "归档作者", "users-round"],
  ["bookmarks", "书签", "bookmark"],
  ["likes", "喜欢", "heart"],
  ["media", "媒体库", "images"],
  ["crawl", "抓取管理", "cloud-download"],
  ["exports", "离线包", "package"],
  ["manage", "管理归档", "database"],
  ["account-import", "X 绑定与导入", "folder-input"],
  ["users", "用户权限", "users-round"],
];

export const home = "/?collection=all";
export function Logo({ small = false }) {
  return (
    <span className="inline-flex items-center gap-2 font-extrabold">
      <Icon icon="archive:box" size={small ? 26 : 31} />
      <span className={small ? "text-lg" : "hidden text-[22px] xl:inline"}>
        备份站
      </span>
    </span>
  );
}

export function SiteAvatar() {
  return (
    <span
      aria-hidden
      className="grid size-10 shrink-0 place-items-center rounded-full bg-accent text-white"
    >
      <Icon icon="lucide:layers" size={23} />
    </span>
  );
}

const secondary = new Set(["manage", "account-import", "users"]);

// Use the browser's top layer so the rail can scroll on very short screens
// without clipping the menu or intercepting a click outside it.
function More({ current, children }) {
  const trigger = useRef(null);
  const menu = useRef(null);
  const [expanded, setExpanded] = useState(false);
  useLayoutEffect(() => {
    const popup = menu.current;
    const anchor = trigger.current;
    function place() {
      const box = anchor.getBoundingClientRect();
      if (!box.width) return popup.hidePopover();
      const above = box.top - 8;
      const below = innerHeight - box.bottom - 8;
      popup.style.left = Math.min(box.left, innerWidth - 200) + "px";
      popup.style.maxHeight = Math.max(above, below) - 8 + "px";
      popup.style.bottom =
        above >= below ? innerHeight - box.top + 8 + "px" : "auto";
      popup.style.top = above < below ? box.bottom + 8 + "px" : "auto";
    }
    function toggle(event) {
      if (event.newState === "open") place();
    }
    popup.addEventListener("beforetoggle", toggle);
    const rail = anchor.closest("aside");
    if (expanded) {
      rail.addEventListener("scroll", place);
      window.addEventListener("resize", place);
    }
    return () => {
      popup.removeEventListener("beforetoggle", toggle);
      rail.removeEventListener("scroll", place);
      window.removeEventListener("resize", place);
    };
  }, [expanded]);
  return (
    <div className="flex justify-center xl:justify-start">
      <button
        ref={trigger}
        popoverTarget="archive-more"
        aria-expanded={expanded}
        aria-label="更多"
        title="更多"
        className={
          "flex h-12 items-center gap-[21px] rounded-full px-[11px] text-[17px] font-medium transition-colors hover:bg-content/[.06] aria-expanded:bg-content/[.055] xl:pr-5 " +
          (current ? "font-bold" : "")
        }
      >
        <Icon
          icon="lucide:circle-ellipsis"
          size={26}
          strokeWidth={current ? 2.5 : 2}
        />
        <span className="hidden xl:block">更多</span>
      </button>
      <div
        ref={menu}
        id="archive-more"
        role="group"
        aria-label="更多功能"
        popover="auto"
        onToggle={(e) => setExpanded(e.newState === "open")}
        onClick={(e) => {
          if (e.target.closest("a,button")) menu.current.hidePopover();
        }}
        onKeyDown={(e) => {
          if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(e.key)) return;
          e.preventDefault();
          const rows = [...menu.current.querySelectorAll("button,a")];
          const index = rows.indexOf(document.activeElement);
          const next =
            e.key === "Home"
              ? 0
              : e.key === "End"
                ? rows.length - 1
                : (index + rows.length + (e.key === "ArrowDown" ? 1 : -1)) %
                  rows.length;
          rows[next].focus();
        }}
        className="fixed inset-auto m-0 w-max min-w-[156px] overflow-y-auto overscroll-contain rounded-[18px] border border-content/10 bg-canvas py-1 text-content shadow-[0_8px_28px_rgba(0,0,0,.14)] motion-safe:transition-[opacity,scale] motion-safe:duration-150 starting:scale-95 starting:opacity-0"
      >
        {children}
      </div>
    </div>
  );
}

function Links({ section, open, close, drawer = false, bottom = false }) {
  const router = useRouter();
  const { admin } = useSession();
  const rail = !drawer && !bottom;
  function row([path, name, icon], compact = false) {
    const active = path === section;
    const label = !admin && path === "crawl" ? "我的抓取" : name;
    const classes = bottom
      ? "flex h-full flex-1 items-center justify-center rounded-full motion-safe:transition-transform motion-safe:active:scale-90"
      : compact
        ? "flex min-h-10 w-full items-center gap-3 px-4 text-[15px] font-medium transition-colors hover:bg-content/[.06]"
        : "group flex w-full items-center " +
          (drawer ? "" : "justify-center xl:justify-start");
    const content = (
      <span
        className={
          bottom
            ? "relative"
            : compact
              ? "contents"
              : "inline-flex items-center rounded-full transition-colors duration-150 group-hover:bg-content/[.06] " +
                (drawer
                  ? "gap-5 p-3 text-lg"
                  : "h-12 gap-[21px] px-[11px] text-[17px] xl:pr-5 [@media(min-height:860px)]:h-[52px]")
        }
      >
        <Icon
          icon={active && icon === "house" ? "archive:home" : "lucide:" + icon}
          size={compact ? 19 : bottom ? 25 : 26}
          strokeWidth={active ? 2.5 : 2}
          fill={
            active && ["bookmark", "heart"].includes(icon)
              ? "currentColor"
              : undefined
          }
        />
        {!bottom && (
          <span
            className={
              (rail && !compact ? "hidden xl:block " : "") +
              (active ? "font-bold" : "font-medium")
            }
          >
            {label}
          </span>
        )}
        {bottom && active && (
          <span className="absolute -top-1 -right-1 size-2 rounded-full bg-accent ring-2 ring-canvas" />
        )}
      </span>
    );
    if (path === "stats" || path === "settings")
      return (
        <button key={path} className={classes} onClick={() => open(path)}>
          {content}
        </button>
      );
    const href = path ? "/" + path : home;
    return (
      <Link
        key={path}
        href={href}
        prefetch={false}
        aria-current={active ? "page" : undefined}
        aria-label={label}
        title={label}
        onNavigate={(e) => {
          const here = location.pathname + location.search === href;
          e.preventDefault();
          const follow = () => {
            if (!here) return switchSection(router, href);
            window.scrollTo({
              top: 0,
              behavior: matchMedia("(prefers-reduced-motion: reduce)").matches
                ? "instant"
                : "smooth",
            });
          };
          if (close) close(follow);
          else follow();
        }}
        className={classes}
      >
        {content}
      </Link>
    );
  }
  const allowed = destinations.filter(([path]) =>
    bottom
      ? ["", "search", "bookmarks", "crawl", "authors"].includes(path)
      : admin || !["manage", "exports", "users"].includes(path),
  );
  const stats = ["stats", "归档统计", "chart-no-axes-column"];
  return (
    <nav
      aria-label={bottom ? "底部导航" : drawer ? "所有页面" : "主导航"}
      className={
        bottom ? "flex h-16 w-full items-center justify-between" : "w-full"
      }
    >
      {allowed
        .filter(([path]) => !rail || !admin || !secondary.has(path))
        .map((item) => row(item))}
      {drawer && admin && row(stats)}
      {rail && admin && (
        <More current={secondary.has(section)}>
          {allowed
            .filter(([path]) => secondary.has(path))
            .map((item) => row(item, true))}
          {row(stats, true)}
          {row(["settings", "设置和隐私", "settings"], true)}
        </More>
      )}
    </nav>
  );
}

export function Navigation({ section, open }) {
  const { user, capture } = useSession();
  const selecting = useInlineCleanup()?.active;
  return (
    <>
      <aside
        aria-label="站点导航"
        className="sticky top-0 hidden h-dvh w-20 shrink-0 flex-col items-center overflow-y-auto px-2 [scrollbar-width:none] min-[680px]:flex xl:w-[275px] xl:items-start xl:pr-3 xl:pl-[31px]"
      >
        <Link
          href={home}
          aria-label="备份站首页"
          className="mt-1 mb-[14px] inline-flex min-h-12 items-center rounded-full px-[10px] transition-colors hover:bg-content/10"
        >
          <Icon icon="archive:box" size={28} />
        </Link>
        <Links section={section} open={open} />
        {capture && (
          <button
            onClick={() => open("capture")}
            className="my-3 grid min-h-12 w-12 shrink-0 place-items-center rounded-full bg-content text-[17px] font-bold text-canvas hover:opacity-90 xl:w-full"
            aria-label="备份帖子"
            title="备份帖子 (N)"
          >
            <span className="hidden xl:inline">备份帖子</span>
            <span className="xl:hidden">
              <Icon icon="lucide:plus" size={25} />
            </span>
          </button>
        )}
        <div className="mt-auto w-full py-3">
          <button
            className="flex w-full items-center justify-center gap-3 rounded-full py-2 text-left transition-colors hover:bg-content/[.06] xl:justify-start xl:pr-3 xl:pl-1"
            aria-label="设置"
            title="设置"
            onClick={() => open("settings")}
          >
            <span
              aria-hidden
              className="grid size-10 shrink-0 place-items-center rounded-full bg-content/10 text-lg font-bold uppercase"
            >
              {user.username.slice(0, 1)}
            </span>
            <span className="hidden min-w-0 flex-1 xl:block">
              <b className="block truncate text-[15px]">{user.username}</b>
              <span className="block text-sm text-secondary">
                {user.role === "admin" ? "管理员" : "我的归档"}
              </span>
            </span>
            <span className="hidden xl:block">
              <Icon icon="lucide:ellipsis" />
            </span>
          </button>
        </div>
      </aside>
      <div className="fixed inset-x-0 bottom-0 z-30 border-t border-outline/70 bg-canvas/90 px-4 pb-[calc(4px+env(safe-area-inset-bottom))] backdrop-blur-xl min-[680px]:hidden">
        <Links section={section} bottom />
        {capture &&
          !selecting &&
          ![
            "crawl",
            "exports",
            "manage",
            "posts",
            "account-import",
            "users",
          ].includes(section) && (
            <button
              aria-label="备份帖子"
              className="absolute right-4 bottom-[calc(100%+12px)] grid size-14 place-items-center rounded-full bg-accent text-white shadow-[0_5px_15px_#0003] motion-safe:transition-transform motion-safe:duration-150 motion-safe:active:scale-95"
              onClick={() => open("capture")}
            >
              <Icon icon="lucide:plus" size={29} />
            </button>
          )}
      </div>
    </>
  );
}

export function Drawer({ section, open, close }) {
  const panel = useRef(null);
  const pending = useRef(null);
  const drag = useRef(null);
  function endDrag(cancel = false) {
    const el = panel.current;
    const offset = el.style.translate;
    drag.current = null;
    if (!offset || pending.current) return;
    if (!cancel && -parseFloat(offset) >= el.clientWidth / 4) {
      dismiss();
      return;
    }
    el.style.translate = "";
    if (!matchMedia("(prefers-reduced-motion: reduce)").matches)
      el.animate(
        { translate: [offset, "0px"] },
        { duration: 150, easing: "ease-out" },
      );
  }
  // Consume the drawer's history entry before following a link or opening a dialog.
  function dismiss(after) {
    if (pending.current) return;
    pending.current = () => {
      close();
      after?.();
    };
    history.back();
  }
  useLayoutEffect(() => {
    const el = panel.current;
    const desktop = matchMedia("(min-width: 680px)");
    el.showModal();
    async function back() {
      const finish = pending.current || close;
      pending.current = finish;
      if (!matchMedia("(prefers-reduced-motion: reduce)").matches) {
        // Reverse the existing slide and scrim, including partial entrances.
        const animations = el
          .getAnimations({ subtree: true })
          .filter(
            (a) =>
              a.animationName === "archive-dim" ||
              (!el.style.translate && a.animationName === "archive-slide"),
          );
        for (const animation of animations) animation.reverse();
        if (el.style.translate) {
          animations.push(
            el.animate(
              { translate: [el.style.translate, "-100%"] },
              { duration: 130, easing: "ease-out", fill: "forwards" },
            ),
          );
        }
        await Promise.allSettled(animations.map((a) => a.finished));
      }
      if (!el.open) return;
      el.close();
      finish();
    }
    function resize() {
      if (desktop.matches) dismiss();
    }
    window.addEventListener("popstate", back, { once: true });
    desktop.addEventListener("change", resize);
    return () => {
      window.removeEventListener("popstate", back);
      desktop.removeEventListener("change", resize);
      el.close();
    };
  }, [close]);
  const switchDialog = (name) => dismiss(() => open(name));
  return (
    <dialog
      aria-label="备份站导航"
      ref={panel}
      onTouchStart={(e) => {
        if (e.touches.length !== 1) return endDrag(true);
        const point = e.touches[0];
        if (point.clientX < e.currentTarget.clientWidth) drag.current = point;
      }}
      onTouchMove={(e) => {
        if (!drag.current || pending.current) return;
        if (e.touches.length !== 1) return endDrag(true);
        const el = e.currentTarget;
        const dx = e.touches[0].clientX - drag.current.clientX;
        const dy = e.touches[0].clientY - drag.current.clientY;
        if (Math.abs(dy) > Math.max(10, Math.abs(dx))) return endDrag(true);
        if (dx < -8 || el.style.translate)
          el.style.translate = Math.min(0, dx) + "px";
      }}
      onTouchEnd={() => endDrag()}
      onTouchCancel={() => endDrag(true)}
      onCancel={(e) => {
        e.preventDefault();
        dismiss();
      }}
      onClick={(e) => {
        if (
          e.target === e.currentTarget &&
          e.clientX >= e.currentTarget.getBoundingClientRect().right
        )
          dismiss();
      }}
      className="archive-drawer m-0 h-dvh max-h-dvh w-[min(86vw,320px)] touch-pan-y touch-pinch-zoom overflow-y-auto overscroll-contain bg-canvas px-4 pb-[max(1.5rem,env(safe-area-inset-bottom))] text-content shadow-xl [animation-fill-mode:both] backdrop:[animation-fill-mode:both]"
    >
      <div className="sticky top-0 z-10 mb-4 flex h-14 items-center justify-between bg-canvas">
        <Logo small />
        <button
          className={iconButton}
          aria-label="关闭导航"
          onClick={() => dismiss()}
        >
          <Icon icon="lucide:x" />
        </button>
      </div>
      <Links section={section} open={switchDialog} close={dismiss} drawer />
      <button
        className="mt-3 flex w-full items-center gap-5 border-t border-line px-3 py-4 text-xl transition-colors hover:bg-surface"
        onClick={() => switchDialog("settings")}
      >
        <Icon icon="lucide:settings" size={25} />
        设置
      </button>
    </dialog>
  );
}

export function Composer({ modal = false, embedded = false, done }) {
  const { user, admin } = useSession();
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const box = useRef(null);
  async function submit(e) {
    e.preventDefault();
    if (busy || !text.trim()) return;
    if (!admin) {
      for (const line of text
        .split(/\r?\n/)
        .map((item) => item.trim())
        .filter(Boolean)) {
        const post = /\/status(?:es)?\/\d+/i.test(line);
        if (post && !user.canCapturePost) return setError("没有抓取帖子权限。");
        if (!post && !user.canCaptureAccount)
          return setError("没有抓取账号权限，请只提交帖子链接。");
      }
    }
    setBusy(true);
    setError("");
    try {
      const data = await mutate("/crawl", "POST", { text: text.trim() });
      const skipped = data.duplicates - (data.linked || 0);
      const result = [
        data.queued && "已加入 " + data.queued + " 个抓取任务",
        data.added && "已添加 " + data.added + " 个账号",
        data.linked && "正在关联已有归档 " + data.linked + " 项",
        skipped > 0 && "已跳过 " + skipped + " 个重复项",
        data.excluded && data.excluded + " 项已排除",
      ]
        .filter(Boolean)
        .join("，");
      setText("");
      done(result || "已处理");
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <form
      onSubmit={submit}
      className={
        "flex gap-3 " +
        (modal
          ? "pt-3"
          : "border-b border-line px-4 pt-4 pb-2 " +
            (embedded ? "" : "max-[679px]:hidden"))
      }
    >
      <SiteAvatar />
      <div className="min-w-0 flex-1">
        <textarea
          ref={box}
          rows={modal ? 4 : 1}
          disabled={busy}
          maxLength={12000}
          autoFocus={modal}
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (
              e.key === "Enter" &&
              (e.ctrlKey || e.metaKey) &&
              !e.nativeEvent.isComposing
            )
              e.currentTarget.form.requestSubmit();
          }}
          className="block max-h-52 min-h-11 w-full resize-none bg-transparent py-2 text-xl leading-6 wrap-anywhere caret-accent outline-none placeholder:text-secondary [field-sizing:content] focus-visible:outline-none"
          aria-label="帖子链接或作者账号"
          placeholder={
            !admin && !user.canCaptureAccount
              ? "粘贴帖子链接"
              : !admin && !user.canCapturePost
                ? "粘贴账号主页或 @用户名"
                : "粘贴帖子链接或 @用户名"
          }
        />
        {(text || modal || embedded) && (
          <p className="flex gap-1.5 border-b border-line py-2 text-[13px] text-secondary">
            <Icon icon="lucide:lock-keyhole" size={16} />
            {admin
              ? "每行一项。提交账号或主页链接会加入定期同步，提交帖子链接不会。"
              : "每行一项。已有内容会关联到你的归档，其余内容等待抓取。"}
          </p>
        )}
        {error && (
          <p role="alert" className="py-2 text-sm text-danger">
            {error}
          </p>
        )}
        <div className="mt-4 flex items-center justify-between">
          <div className="-ml-2 flex text-accent">
            {[
              [null, "link", "输入帖子链接"],
              [admin ? "/manage" : "/account-import", "file-up", "从文件导入"],
              ["/crawl", "list-checks", "查看抓取队列"],
            ].map(([href, icon, title]) => {
              const attr = {
                className:
                  "grid size-9 place-items-center rounded-full hover:bg-accent/10",
                title,
                "aria-label": title,
                children: <Icon icon={"lucide:" + icon} size={19} />,
              };
              return href ? (
                <Link key={icon} href={href} prefetch={false} {...attr} />
              ) : (
                <button
                  key={icon}
                  type="button"
                  {...attr}
                  onClick={() => box.current?.focus()}
                />
              );
            })}
          </div>
          <button
            className={primary}
            disabled={busy || !text.trim()}
            aria-label="加入队列"
          >
            {busy ? "提交中…" : modal ? "加入队列" : "备份"}
          </button>
        </div>
      </div>
    </form>
  );
}
