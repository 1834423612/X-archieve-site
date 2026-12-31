"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import ArchiveVideo from "./ArchiveVideo";
import PostPoll from "./PostPoll";
import ReplyPages from "./ReplyPages";
import { threadReplyText } from "./post-text.mjs";
import { AuthorLink } from "./AuthorCard";
import { clipKey, postAuthor, postByline, postEventUrl, RepostHeader } from "./Repost";
import { downloadUrl, localMedia, mutate, dateLabel, useResource } from "./client";
import {
  AuthorName,
  Avatar,
  ErrorBox,
  UnavailableReply,
} from "./Shared";
import useClipNavigation from "./useClipNavigation";
import { useMarkSnapshot } from "./usePostMarks";
import { useSession } from "./SessionGate";
import PersonalDelete from "./PersonalDelete";
import { mediaStatusLabel, previewErrorLabel } from "./useMediaAvailability";
import { useInlineCleanup } from "./InlineCleanup";
import { menuItem, PostPopover } from "./PostMenus";
import Icon from "./Icon";
import { mediaSurface } from "./mediaSurface";
import styles from "./MediaViewer.module.css";

const control =
  "grid size-9 shrink-0 place-items-center rounded-full bg-black/75 text-white backdrop-blur-sm hover:bg-zinc-800/95 focus-visible:outline-white max-[899px]:size-10 max-[899px]:bg-[#222e39]/95";
const wide = "(min-width: 900px)";

export function MediaPostActions({ post, tile = false, onRemoved }) {
  const cleanup = useInlineCleanup();
  if (!cleanup || !post?.id || cleanup.isRemoved(post.id)) return null;
  const checked = cleanup.has(post.id);
  return (
    <PostPopover
      name="管理整条帖子"
      label={"管理整条帖子" + (checked ? "，已选择" : "")}
      triggerClass={
        tile
          ? "absolute top-0 right-0 grid size-11 place-items-center text-white transition-opacity group-focus-within/tile:opacity-100 group-hover/tile:opacity-100 pointer-fine:opacity-0"
          : control + (checked ? " ring-2 ring-accent" : "")
      }
      trigger={
        <span
          className={
            tile
              ? "grid size-7 place-items-center rounded-full bg-black/70 hover:bg-black/90"
              : ""
          }
        >
          <Icon
            icon={
              tile
                ? "lucide:ellipsis"
                : checked
                  ? "lucide:circle-check"
                  : "lucide:list-checks"
            }
            size={19}
          />
        </span>
      }
    >
      {(close) => (
        <>
          <p className="px-4 py-2 text-[13px] text-secondary">
            整条帖子 · {post.media?.length || 0} 个附件
          </p>
          <button
            type="button"
            className={menuItem}
            onClick={() => {
              close();
              cleanup.toggle(post);
            }}
          >
            <Icon icon={checked ? "lucide:circle-check" : "lucide:circle"} />
            {checked ? "取消选择这条帖子" : "选择整条帖子"}
          </button>
          {cleanup.active && (
            <button
              type="button"
              className={menuItem}
              onClick={() => {
                close();
                cleanup.cancel();
              }}
            >
              <Icon icon="lucide:x" />
              退出多选
            </button>
          )}
          <button
            type="button"
            className={menuItem + " text-danger"}
            onClick={() => {
              close();
              cleanup.review(cleanup.active ? undefined : post, onRemoved);
            }}
          >
            <Icon icon="lucide:trash-2" />
            {cleanup.active
              ? "删除所选 " + cleanup.count + " 条帖子"
              : "删除整条帖子"}
          </button>
        </>
      )}
    </PostPopover>
  );
}

// Prefer the next video when browsing clips. Never pick another slide of
// a deleted post, a nested quote, or a card outside the current list.
function successor(posts, post, index, removed) {
  const at = posts.findIndex((p) => clipKey(p) === clipKey(post));
  if (at < 0) return;
  if (!removed.includes(post.id)) return { post, index };
  const remaining = [
    ...posts.slice(at + 1),
    ...posts.slice(0, at).reverse(),
  ].filter((p) => p.media?.length && !removed.includes(p.id));
  if (post.media[index]?.kind === "video") {
    for (const p of remaining) {
      const clip = p.media.findIndex(
        (m) => m.kind === "video" && localMedia(m.url),
      );
      if (clip !== -1) return { post: p, index: clip };
    }
  }
  if (remaining.length) return { post: remaining[0], index: 0 };
}

function MediaByline({ post, close, overlay }) {
  const { author } = postByline(post);
  const className =
    "flex min-w-0 flex-1 items-center " +
    (overlay ? "gap-3 text-white" : "gap-2");
  const content = (
    <>
      <Avatar author={author} />
      <span className={"min-w-0 leading-5 " + (overlay ? "drop-shadow" : "")}>
        <b
          className={
            "block truncate " + (author.id && !overlay ? "hover:underline" : "")
          }
        >
          <AuthorName author={author} />
        </b>
        {author.handle && (
          <span
            className={
              "block truncate " +
              (overlay ? "text-sm text-white/90" : "text-secondary")
            }
          >
            @{author.handle}
          </span>
        )}
      </span>
    </>
  );
  if (!author.id && post.repostAuthor)
    return <span className={className}>{content}</span>;
  const href = author.id
    ? "/authors/" + encodeURIComponent(author.id)
    : postEventUrl(post);
  return overlay ? (
    <Link href={href} prefetch={false} className={className}>
      {content}
    </Link>
  ) : (
    <AuthorLink
      author={author}
      href={href}
      onClick={close}
      className={className}
    >
      {content}
    </AuthorLink>
  );
}

function ReplySkeleton() {
  return (
    <div
      role="status"
      aria-label="正在读取回复"
      className="motion-safe:animate-pulse"
    >
      {[0, 1, 2].map((row) => (
        <div
          key={row}
          aria-hidden="true"
          className="flex gap-2 border-b border-line px-4 py-3"
        >
          <div className="size-10 shrink-0 rounded-full bg-line" />
          <div className="flex-1 space-y-2 py-1">
            <div className="h-3 w-2/5 rounded-full bg-outline/70" />
            <div className="h-3 rounded-full bg-line" />
            <div
              className={
                "h-3 rounded-full bg-line " + (row === 1 ? "w-1/2" : "w-3/4")
              }
            />
          </div>
        </div>
      ))}
    </div>
  );
}

function PanelReply({ reply, close, root }) {
  const { author, createdAt } = postByline(reply);
  const name = (
    <>
      <b>
        <AuthorName author={author} />
      </b>
      {author.handle && (
        <span className="text-secondary"> @{author.handle}</span>
      )}
    </>
  );
  return (
    <div className="relative flex gap-2 border-b border-line px-4 py-3 hover:bg-hover">
      {author.id ? (
        <AuthorLink
          author={author}
          onClick={close}
          aria-label="查看作者主页"
          className="relative z-10 h-fit shrink-0"
        >
          <Avatar author={author} />
        </AuthorLink>
      ) : (
        <Avatar author={author} />
      )}
      <div className="min-w-0 flex-1 leading-5">
        <div className="relative z-10 w-fit max-w-full">
          <RepostHeader post={reply} compact onClick={close} />
        </div>
        <p className="truncate">
          {author.id ? (
            <AuthorLink
              author={author}
              onClick={close}
              className="relative z-10 hover:[&_b]:underline"
            >
              {name}
            </AuthorLink>
          ) : (
            name
          )}
          {createdAt && (
            <span className="text-secondary"> · {dateLabel(createdAt)}</span>
          )}
        </p>
        <Link
          href={postEventUrl(reply)}
          prefetch={false}
          onClick={close}
          dir="auto"
          className="block whitespace-pre-wrap wrap-anywhere after:absolute after:inset-0"
        >
          {threadReplyText(reply.text,
            reply.replyTo === root.id ? postAuthor(root)?.handle : reply.parentAuthor?.handle)}
          {!!reply.media?.length && (
            <span className="block text-link">
              查看 {reply.media.length} 项媒体
            </span>
          )}
        </Link>
        <PostPoll poll={reply.poll} postId={reply.id} />
      </div>
    </div>
  );
}

function ReplySheetHandle({ close }) {
  const drag = useRef(null);
  const moved = useRef(false);
  const handle = useRef(null);
  useEffect(() => {
    const el = handle.current;
    // Tell the browser this drag cannot start a fling. Otherwise Chrome
    // consumes the next tap to stop scrolling, even after the sheet closes.
    const own = (e) => {
      if (drag.current && e.cancelable && e.touches.length === 1)
        e.preventDefault();
    };
    el.addEventListener("touchmove", own, { passive: false });
    return () => el.removeEventListener("touchmove", own);
  }, []);
  function finish(event) {
    const point = drag.current;
    if (!point || event.pointerId !== point.id) return;
    drag.current = null;
    const sheet = event.currentTarget.parentElement;
    sheet.style.removeProperty("translate");
    if (event.type === "pointerup" && event.clientY - point.y > 64) close();
  }
  return (
    <button
      type="button"
      ref={handle}
      aria-label="关闭评论"
      className="sticky top-0 z-20 grid h-8 w-full shrink-0 touch-none cursor-grab place-items-center bg-canvas active:cursor-grabbing"
      onPointerDown={(event) => {
        if (!event.isPrimary || event.button !== 0) return;
        const id = event.pointerId;
        event.currentTarget.setPointerCapture(id);
        moved.current = false;
        drag.current = { id, y: event.clientY };
      }}
      onPointerMove={(event) => {
        const point = drag.current;
        if (!point || point.id !== event.pointerId) return;
        if (Math.abs(event.clientY - point.y) > 6) moved.current = true;
        const dy = Math.max(0, event.clientY - point.y);
        event.currentTarget.parentElement.style.translate = "0 " + dy + "px";
      }}
      onPointerCancel={finish}
      onLostPointerCapture={finish}
      onPointerUp={finish}
      onClick={(e) => {
        if (!e.detail || !moved.current) close();
      }}
    >
      <span aria-hidden="true" className="h-1 w-9 rounded-full bg-outline" />
    </button>
  );
}

function PostPanelContent({ post, close, actions }) {
  const path = postEventUrl(post);
  const [revision, setRevision] = useState(0);
  const [denied, setDenied] = useState(null);
  const { data, error } = useResource(path, revision);
  if (denied) return <ErrorBox text={denied.message} />;
  const { createdAt } = postByline(post);
  const metrics = post.metrics || {};
  return (
    <>
      <div className="border-b border-line px-4 pt-3">
        <RepostHeader post={post} onClick={close} compact />
        <div className="flex items-center gap-2">
          <MediaByline post={post} close={close} />
          <Link
            href={postEventUrl(post)}
            aria-label="打开帖子"
            title="打开帖子"
            onClick={close}
            className="grid size-9 place-items-center rounded-full text-secondary hover:bg-accent/10 hover:text-accent"
          >
            <Icon icon="lucide:arrow-up-right" />
          </Link>
        </div>
        {post.text && (
          <p
            dir="auto"
            className="mt-3 text-[17px] leading-6 whitespace-pre-wrap wrap-anywhere"
          >
            {post.text}
          </p>
        )}
        <PostPoll poll={data?.post?.poll ?? post.poll} postId={post.id} />
        {(!post.repostAuthor || createdAt) && (
          <Link
            href={postEventUrl(post)}
            onClick={close}
            className="my-4 block text-secondary hover:underline"
          >
            {dateLabel(createdAt, true)}
            {metrics.views != null && (
              <>
                {" "}
                ·{" "}
                <b className="text-content">
                  {metrics.views.toLocaleString("zh-CN")}
                </b>{" "}
                次查看
              </>
            )}
          </Link>
        )}
      </div>
      {actions && (
        <div
          className="mx-4 flex h-12 items-center justify-between border-b border-line text-secondary"
          onClick={(e) => {
            if (e.target.closest('a[href^="/posts/"]')) close();
          }}
        >
          {actions}
        </div>
      )}
      <h2 className="border-b border-line px-4 py-3 font-bold">已归档回复</h2>
      {error ? (
        <ErrorBox text={error} />
      ) : !data ? (
        <ReplySkeleton />
      ) : (
        <ReplyPages
          path={path}
          head={data}
          revoked={setDenied}
          reload={() => setRevision((value) => value + 1)}
          empty={<p className="px-4 py-6 text-center text-sm text-secondary">暂无已归档回复</p>}
        >
          {(rows) => rows.map((reply) => reply.unavailable ? (
            <UnavailableReply key={reply.id} reason={reply.unavailable} panel />
          ) : (
            <PanelReply key={reply.id} reply={reply} close={close} root={post} />
          ))}
        </ReplyPages>
      )}
    </>
  );
}

function Photograph({ item, zoom, toggle, dismiss, onTap }) {
  const [failed, setFailed] = useState(false);
  const panel = useRef(null);
  const anchor = useRef(null);
  const lastTap = useRef(null);
  function magnify(e) {
    const box = panel.current.getBoundingClientRect();
    anchor.current = { x: e.clientX - box.left, y: e.clientY - box.top };
    toggle();
  }
  function tap(e) {
    if (dismissOutside(e) || e.target.tagName !== "IMG") return;
    const previous = lastTap.current;
    // A click in the panel between two image clicks breaks a mouse double
    // click. Touch browsers need their own timing when pinch zoom is enabled.
    const mouse = e.nativeEvent.pointerType === "mouse";
    const doubleTap = mouse
      ? e.detail === 2
      : previous &&
        e.timeStamp - previous.at < 300 &&
        Math.hypot(e.clientX - previous.x, e.clientY - previous.y) < 28;
    if (doubleTap) {
      lastTap.current = null;
      return magnify(e);
    }
    lastTap.current = mouse
      ? null
      : { at: e.timeStamp, x: e.clientX, y: e.clientY };
    onTap();
  }
  const drag = useRef(null);
  const url = localMedia(item.url);
  useLayoutEffect(() => {
    const el = panel.current;
    if (!el || !zoom) return;
    el.scrollLeft = anchor.current?.x ?? (el.scrollWidth - el.clientWidth) / 2;
    el.scrollTop = anchor.current?.y ?? (el.scrollHeight - el.clientHeight) / 2;
    anchor.current = null;
  }, [zoom]);
  function dismissOutside(e) {
    if (zoom || e.target.tagName !== "IMG" || e.detail > 1 || e.touches?.length)
      return;
    const img = e.target;
    if (!img.naturalWidth || !img.naturalHeight) return;
    const box = img.getBoundingClientRect();
    const scale = Math.min(
      box.width / img.naturalWidth,
      box.height / img.naturalHeight,
    );
    const point = e.changedTouches?.[0] ?? e;
    if (
      Math.abs(point.clientX - box.left - box.width / 2) >
        (img.naturalWidth * scale) / 2 ||
      Math.abs(point.clientY - box.top - box.height / 2) >
        (img.naturalHeight * scale) / 2
    ) {
      // A tap immediately after a flick may not generate a click.
      e.preventDefault();
      dismiss();
      return true;
    }
  }
  if (!url || failed)
    return (
      <span className="grid size-full place-items-center">
        {url ? previewErrorLabel() : mediaStatusLabel(item)}
      </span>
    );
  return (
    <div
      {...mediaSurface}
      ref={panel}
      onPointerDown={(e) => {
        if (!zoom || e.pointerType !== "mouse" || e.button !== 0) return;
        const el = e.currentTarget;
        el.setPointerCapture(e.pointerId);
        drag.current = {
          x: e.clientX + el.scrollLeft,
          y: e.clientY + el.scrollTop,
        };
      }}
      onPointerMove={(e) => {
        if (!drag.current) return;
        e.currentTarget.scrollLeft = drag.current.x - e.clientX;
        e.currentTarget.scrollTop = drag.current.y - e.clientY;
      }}
      onLostPointerCapture={() => {
        drag.current = null;
      }}
      onClick={tap}
      onTouchEnd={dismissOutside}
      className={
        zoom
          ? "size-full cursor-grab overflow-auto overscroll-contain [scrollbar-width:none] active:cursor-grabbing"
          : "size-full cursor-default touch-pinch-zoom"
      }
    >
      <img
        src={url}
        alt={item.alt || "归档图片"}
        draggable={false}
        onError={() => setFailed(true)}
        className={
          "object-contain select-none [-webkit-touch-callout:none] [-webkit-user-drag:none] " +
          (zoom ? "h-[200%] w-[200%] max-w-none" : "size-full")
        }
      />
    </div>
  );
}

function MediaTrack({
  index,
  count,
  zoom,
  step,
  pullToClose,
  vertical,
  split,
  children,
}) {
  const touch = useRef(null);
  const suppressClick = useRef(false);
  const track = useRef(null);
  const wheel = useRef({});
  useEffect(() => {
    // A passive React touchmove lets the browser consume the following tap
    // to stop a fling. Cancel only a viewer drag, never a pinch or a slider.
    const el = track.current;
    function ownDrag(e) {
      const drag = touch.current;
      if (!drag || drag.edge || !e.cancelable || e.touches.length !== 1) return;
      const finger = e.touches[0];
      if (Math.hypot(finger.clientX - drag.x, finger.clientY - drag.y) >= 8)
        e.preventDefault();
    }
    function hold() {
      // The player now owns this movement, including touchend which can
      // arrive after pointerup. Never translate the track or change clips.
      suppressClick.current = true;
      reset(el.firstElementChild);
    }
    el.addEventListener("touchmove", ownDrag, { passive: false });
    el.addEventListener("archive:hold-speed", hold);
    return () => {
      el.removeEventListener("touchmove", ownDrag);
      el.removeEventListener("archive:hold-speed", hold);
    };
  }, []);
  function browse(e) {
    if (
      split || zoom ||
      e.ctrlKey ||
      e.metaKey ||
      document.fullscreenElement ||
      window.visualViewport?.scale > 1.01 ||
      e.target.closest("button,input,a,[data-controls],[data-rates]")
    )
      return;
    const horizontal = Math.abs(e.deltaX) > Math.abs(e.deltaY);
    if (horizontal ? count < 2 : !vertical) return;
    const value =
      (horizontal ? e.deltaX : e.deltaY) *
      (e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? 500 : 1);
    const w = wheel.current;
    if (
      !w.last ||
      e.timeStamp - w.last > 190 ||
      w.axis !== horizontal ||
      Math.sign(w.total) !== Math.sign(value)
    ) {
      w.total = 0;
      w.used = false;
    }
    w.axis = horizontal;
    w.last = e.timeStamp;
    w.total += value;
    if (!w.used && Math.abs(w.total) >= 60) {
      w.used = true;
      if (horizontal) step(Math.sign(w.total));
      else vertical.change(Math.sign(w.total));
    }
  }
  function reset(el) {
    const dialog = touch.current?.dialog;
    if (dialog) {
      dialog.style.removeProperty("transition");
      dialog.style.removeProperty("opacity");
    }
    el.style.removeProperty("--pull");
    touch.current = null;
    el.style.removeProperty("transition");
    el.style.removeProperty("--drag");
  }
  function start(e) {
    if (e.touches.length !== 1) {
      suppressClick.current = true;
      return reset(e.currentTarget.firstElementChild);
    }
    suppressClick.current = false;
    // A drag can start on the author or caption. Keep controls, nested
    // menus and seek inputs independent of the clip gesture.
    const inDock = vertical && e.target.closest("[data-post-dock]");
    if (
      split || zoom ||
      document.fullscreenElement ||
      (inDock &&
        e.target.closest("dialog") !== e.currentTarget.closest("dialog")) ||
      (!inDock && e.target.closest("a")) ||
      e.target.closest(
        "button,input,[data-controls],[data-rates],[data-preview-mute],[role=slider]",
      )
    )
      return;
    if (window.visualViewport?.scale > 1.01) {
      suppressClick.current = true;
      return;
    }
    const { clientX: x, clientY: y } = e.touches[0];
    touch.current = {
      x,
      y,
      // Leave both system navigation edges to the browser. A native back
      // gesture should pop the viewer entry, never turn a page at the same time.
      edge: x < 24 || x > window.innerWidth - 24,
      time: e.timeStamp,
      index,
      photo: !!pullToClose && e.target.tagName === "IMG",
    };
  }
  function move(e) {
    const drag = touch.current;
    if (!drag) return;
    const el = e.currentTarget.firstElementChild;
    if (zoom || drag.index !== index || e.touches.length !== 1) {
      suppressClick.current = true;
      return reset(el);
    }
    const dx = e.touches[0].clientX - drag.x;
    const dy = e.touches[0].clientY - drag.y;
    if (!drag.axis && Math.max(Math.abs(dx), Math.abs(dy)) < 8) return;
    suppressClick.current = true;
    if (drag.edge) return;
    // Lock the axis once. A change of direction cancels rather than switching
    // from paging to dismissing the viewer partway through the same gesture.
    if (!drag.axis && vertical && Math.abs(dy) > Math.abs(dx) * 1.3) {
      drag.axis = "clip";
      drag.height = el.clientHeight;
      el.style.transition = "none";
    }
    if (drag.axis === "clip") {
      if (!vertical || Math.abs(dx) > Math.abs(dy) * 1.25) return reset(el);
      const edge = dy < 0 && !vertical.next;
      const y = edge
        ? dy / (2 + Math.abs(dy) / 100)
        : Math.sign(dy) * Math.min(drag.height, Math.abs(dy));
      el.style.setProperty("--pull", y + "px");
      return;
    }
    if (!drag.axis && drag.photo && dy > Math.abs(dx) * 1.5) {
      drag.axis = "y";
      drag.height = el.clientHeight;
      drag.dialog = el.closest("dialog");
      drag.dialog.style.transition = "none";
      el.style.transition = "none";
    }
    if (drag.axis === "y") {
      if (!pullToClose || dy <= Math.abs(dx) * 1.25) return reset(el);
      el.style.setProperty("--pull", dy + "px");
      drag.dialog.style.opacity = 1 - Math.min(0.65, (1.4 * dy) / drag.height);
      return;
    }
    if (count < 2 || Math.abs(dx) <= Math.abs(dy) * 1.25) return reset(el);
    if (!drag.axis) {
      drag.axis = "x";
      drag.width = el.clientWidth;
      // Catch a still-moving slide at its current position without a jump.
      drag.offset = vertical?.photos
        ? 0
        : el.getBoundingClientRect().left -
          el.parentElement.getBoundingClientRect().left +
          index * drag.width;
      el.style.transition = "none";
    }
    const offset = drag.offset + dx;
    const edge = offset > 0 ? index === 0 : index === count - 1;
    const distance = edge ? offset / (3 + Math.abs(offset) / 90) : offset;
    el.style.setProperty("--drag", distance + "px");
  }
  function end(e) {
    const drag = touch.current;
    if (suppressClick.current) e.stopPropagation();
    if (
      !drag?.axis ||
      e.touches.length ||
      !e.changedTouches.length ||
      zoom ||
      drag.index !== index
    )
      return reset(e.currentTarget.firstElementChild);
    const dx = e.changedTouches[0].clientX - drag.x;
    if (drag.axis === "clip") {
      const el = e.currentTarget.firstElementChild;
      const dy = e.changedTouches[0].clientY - drag.y;
      const distance = Math.abs(dy);
      const flick =
        distance >= 44 && distance > (e.timeStamp - drag.time) * 0.55;
      reset(el);
      if (
        !vertical ||
        distance < Math.abs(dx) * 1.25 ||
        (!flick && distance < Math.min(115, drag.height * 0.16))
      )
        return;
      if (dy > 0 && !vertical.prev) return vertical.dismiss();
      if (
        !vertical.photos &&
        (dy > 0 || vertical.next) &&
        !matchMedia("(prefers-reduced-motion: reduce)").matches
      ) {
        // The next slide starts where the preview reached, independently of horizontal paging.
        const gap = (dy < 0 ? 1 : -1) * Math.max(0, drag.height - distance);
        el.style.transition = "none";
        el.style.setProperty("--pull", gap + "px");
        el.getBoundingClientRect();
        requestAnimationFrame(() => {
          el.style.removeProperty("transition");
          el.style.removeProperty("--pull");
        });
      }
      vertical.change(dy < 0 ? 1 : -1);
      return;
    }
    if (drag.axis === "y") {
      const dy = e.changedTouches[0].clientY - drag.y;
      if (
        !pullToClose ||
        dy < Math.min(130, drag.height * 0.2) ||
        dy <= Math.abs(dx) * 1.25
      )
        return reset(e.currentTarget.firstElementChild);
      touch.current = null;
      e.preventDefault();
      const dialog = drag.dialog;
      if (matchMedia("(prefers-reduced-motion: reduce)").matches)
        return pullToClose();
      const finish = dialog.animate(
        { opacity: [dialog.style.opacity, 0], translate: ["0 0", "0 12vh"] },
        { duration: 140, easing: "ease-out", fill: "forwards" },
      );
      finish.onfinish = () => {
        if (dialog.isConnected && dialog.open) pullToClose();
      };
      return;
    }
    reset(e.currentTarget.firstElementChild);
    const distance = Math.abs(dx);
    const flick = distance >= 36 && distance > (e.timeStamp - drag.time) * 0.5;
    if (flick || distance >= Math.min(drag.width * 0.2, 100))
      step(dx < 0 ? 1 : -1);
  }
  return (
    <div
      ref={track}
      onWheel={browse}
      className="relative size-full"
      onTouchStartCapture={start}
      onTouchMove={move}
      onTouchEndCapture={end}
      onTouchCancelCapture={(e) => reset(e.currentTarget.firstElementChild)}
      onPointerDownCapture={() => {
        suppressClick.current = false;
      }}
      onClickCapture={(e) => {
        if (!suppressClick.current || !e.detail) return;
        suppressClick.current = false;
        e.preventDefault();
        e.stopPropagation();
      }}
    >
      <div
        className="relative size-full motion-safe:transition-transform motion-safe:duration-220 motion-safe:ease-[cubic-bezier(.2,.8,.2,1)] motion-reduce:transition-none"
        style={{
          transform: vertical?.photos
            ? `translate3d(var(--drag, 0px),calc(${-index * 100}% + var(--pull, 0px)),0)`
            : `translate3d(calc(${-index * 100}% + var(--drag, 0px)),var(--pull, 0px),0)`,
        }}
      >
        {children}
        {vertical && !vertical.photos &&
          [vertical.prev, vertical.next].map(
            (target, i) =>
              target && (
                <div
                  key={i}
                  aria-hidden="true"
                  className="pointer-events-none absolute grid size-full place-content-center justify-items-center gap-3 bg-black text-white/80"
                  style={{ left: index * 100 + "%", top: i ? "100%" : "-100%" }}
                >
                  <Icon icon="lucide:play" size={32} />
                  {postAuthor(target.post)?.handle && (
                    <span>@{postAuthor(target.post).handle}</span>
                  )}
                </div>
              ),
          )}
      </div>
    </div>
  );
}

function ImageRule({ item }) {
  const [state, setState] = useState({});
  async function block() {
    setState({ busy: true });
    try {
      await mutate(
        "/media/" + encodeURIComponent(item.id) + "/block",
        "POST",
        {},
      );
      setState({ done: true });
    } catch (e) {
      setState({ error: e.message });
    }
  }
  return (
    <>
      <button
        className={control}
        title="今后跳过此作者的相同图片"
        aria-label="今后跳过此作者的相同图片"
        disabled={state.busy || state.done}
        onClick={block}
      >
        <Icon
          icon={state.done ? "lucide:check" : "lucide:image-off"}
          size={18}
        />
      </button>
      {(state.done || state.error) && (
        <span
          className="absolute top-11 right-0 w-max max-w-[80vw] rounded-lg bg-black/90 p-2 text-sm"
          role={state.done ? "status" : "alert"}
        >
          {state.error || "已设置。同一作者今后的相同图片将跳过保存。"}
        </span>
      )}
    </>
  );
}

function PostDock({ post, hidden, onRemoved, children }) {
  return (
    <div
      data-post-dock
      className={styles.dock}
      inert={hidden}
      aria-hidden={hidden}
    >
      <div className="mx-auto w-full max-w-[560px]">
        <div className="min-w-0 pb-3" key={clipKey(post)}>
          <RepostHeader post={post} compact overlay />
          <div className="flex items-center gap-3">
            <MediaByline post={post} overlay />
            <MediaPostActions post={post} onRemoved={onRemoved} />
          </div>
        </div>
        {(post.text || post.article) && (
          <Link
            href={postEventUrl(post)}
            prefetch={false}
            dir="auto"
            className="mb-3 line-clamp-2 text-base leading-[21px] whitespace-pre-line text-white drop-shadow wrap-anywhere"
          >
            {post.text || post.article}
          </Link>
        )}
        <div role="group" aria-label="帖子操作" className={styles.actions}>
          {children}
        </div>
      </div>
    </div>
  );
}

export default function MediaViewer(view) {
  const { admin } = useSession();
  const router = useRouter();
  const { initial, close, post: origin, pollGallery } = view;
  const originId = pollGallery || origin?.id;
  const cleanup = useInlineCleanup();
  const [controlsHidden, setHidden] = useState(false);
  const [more, setMore] = useState(false);
  const {
    index,
    items,
    post,
    actions,
    sideActions,
    canBlock,
    playback,
    step,
    vertical: clips,
  } = useClipNavigation(view, () => {
    dialog.current?.focus({ preventScroll: true });
    setZoom(false);
    setHidden(false);
    setMore(false);
  });
  const vertical = pollGallery && items.length > 1
    ? { photos: true, prev: items[index - 1], next: items[index + 1], change: step }
    : clips;
  const [zoom, setZoom] = useState(false);
  const [pinched, setPinched] = useState(false);
  const [desktop, setDesktop] = useState(() => matchMedia(wide).matches);
  const [collapsed, setCollapsed] = useState(false);
  const [thread, setThread] = useState(null);
  const leavingSheet = useRef(false);
  const afterSheet = useRef(null);
  const dialog = useRef(null);
  const side = useRef(null);
  const startUrl = useRef(null);
  const closeRef = useRef(close);
  useLayoutEffect(() => {
    closeRef.current = close;
  }, [close]);
  const item = items[index];
  const video = item.kind === "video";
  const markError = useMarkSnapshot(post?.id)?.error;
  const url = localMedia(item.url);
  const panel = !!post && desktop;
  const pullToClose = !desktop && !video && url ? dismiss : null;
  // Swapping clips replaces the contents, never the panel. Keep its reading
  // position when stepping between attachments of the same post.
  const postKey = clipKey(post);
  const visited = !!post && thread?.key === postKey;
  const split = !desktop && video && visited && thread.open;
  function closeSheet() {
    if (leavingSheet.current) return;
    if (history.state?.archiveComments) {
      leavingSheet.current = true;
      history.back();
    } else setThread(null);
  }
  useLayoutEffect(() => {
    if (split) side.current?.querySelector("button")?.focus({ preventScroll: true });
    else if (visited && !desktop)
      dialog.current?.querySelector('[data-post-dock] a[href$="#replies"]')?.focus({ preventScroll: true });
  }, [split, visited, desktop]);
  useLayoutEffect(() => {
    if (side.current) side.current.scrollTop = 0;
  }, [postKey]);
  const toggle = () => {
    setZoom((z) => !z);
    setHidden(false);
    setMore(false);
  };
  const single = items.length === 1;
  useEffect(() => {
    const viewport = window.visualViewport;
    if (!viewport) return;
    const resize = () => setPinched(viewport.scale > 1.01);
    resize();
    viewport.addEventListener("resize", resize);
    return () => viewport.removeEventListener("resize", resize);
  }, []);
  useEffect(() => {
    const el = dialog.current;
    const media = matchMedia(wide);
    const resize = () => {
      setDesktop(media.matches);
      if (media.matches && !pollGallery && history.state?.archiveComments) closeSheet();
    };
    media.addEventListener("change", resize);
    // A replayed effect (Strict Mode or a resumed tree) still owns its
    // existing entry. Its cleanup restored the URL, not the stack depth.
    const replace = Boolean(view.returnUrl || startUrl.current);
    startUrl.current = view.returnUrl || location.href;
    const back = () => {
      // Closing the poll gallery opened from a reply restores this viewer.
      if (!pollGallery && history.state?.archiveMedia) {
        leavingSheet.current = false;
        setThread((prev) => prev && { ...prev, open: history.state.archiveComments === prev.key });
        const navigate = afterSheet.current;
        afterSheet.current = null;
        navigate?.();
        return;
      }
      el.close();
      startUrl.current = null;
      closeRef.current();
    };
    if (originId) {
      history[replace ? "replaceState" : "pushState"](
        { ...history.state, archiveMedia: true },
        "",
        "#media-" + encodeURIComponent(originId) + "-" + (initial + 1),
      );
      window.addEventListener("popstate", back);
    }
    el.showModal();
    return () => {
      media.removeEventListener("change", resize);
      window.removeEventListener("popstate", back);
      if (
        startUrl.current &&
        history.state?.archiveMedia &&
        location.hash.startsWith("#media-")
      ) {
        const state = { ...history.state };
        delete state.archiveMedia;
        delete state.archiveComments;
        history.replaceState(state, "", startUrl.current);
      }
      el.close();
    };
  }, [originId, pollGallery, initial, view.returnUrl]);
  const activeId = pollGallery || post?.id;
  useEffect(() => {
    if (activeId && startUrl.current)
      history.replaceState(
        { ...history.state, archiveMedia: true },
        "",
        "#media-" + encodeURIComponent(activeId) + "-" + (index + 1),
      );
  }, [activeId, index]);
  function dismiss(navigate = false) {
    dialog.current?.close();
    if (
      activeId &&
      startUrl.current &&
      location.hash.startsWith("#media-") &&
      navigate !== true
    ) {
      startUrl.current = null;
      history.back();
    }
    close();
  }
  function afterRemoval(ids) {
    if (
      !dialog.current?.open ||
      !startUrl.current ||
      (!ids.includes(post.id) && !ids.includes(origin.id))
    )
      return;
    const posts = view.videoFeed?.posts;
    if (!posts) {
      // The detail page handles removal of its own main post and route.
      if (dialog.current.closest("#focused-post")?.dataset.postId !== post.id)
        dismiss();
      return;
    }
    const next = successor(posts, post, index, ids);
    if (next) {
      const list = dialog.current.closest(
        "article[data-reading-item]",
      )?.parentElement;
      const node = list?.querySelector(
        '[data-media-post="' + CSS.escape(clipKey(next.post)) + '"]',
      );
      if (
        node &&
        !node.dispatchEvent(
          new CustomEvent("archive:resume-media", {
            cancelable: true,
            detail: { index: next.index, returnUrl: startUrl.current },
          }),
        )
      ) {
        startUrl.current = null;
        if (node.contains(dialog.current)) return;
        return dismiss(true);
      }
    }
    dismiss();
  }
  const dock =
    !desktop && post && actions ? (
      <PostDock post={post} hidden={controlsHidden || split} onRemoved={afterRemoval}>
        {sideActions ?? actions}
      </PostDock>
    ) : null;
  return (
    <dialog
      ref={dialog}
      tabIndex={-1}
      aria-label="媒体查看器"
      style={split ? { "--video-height": "clamp(min(116px,35dvh), " +
        (item.width > 0 && item.height > 0 ? 100 * item.height / item.width : 56.25) +
        "vw, 42dvh)" } : undefined}
      className="archive-viewer fixed inset-0 m-0 h-dvh max-h-dvh w-screen max-w-full cursor-default overflow-hidden overscroll-y-none border-0 bg-black min-[900px]:bg-black/90 p-0 text-[15px] text-white motion-safe:transition-opacity motion-safe:duration-200 open:flex [&::backdrop]:bg-black/40"
      onClickCapture={(event) => {
        if (
          event.button ||
          event.metaKey ||
          event.ctrlKey ||
          event.shiftKey ||
          event.altKey
        )
          return;
        const link = event.target.closest(
          'a[href^="/authors/"],a[href^="/posts/"]',
        );
        if (!link || link.target || !history.state?.archiveMedia) return;
        // Replace the temporary viewer entry so a single back restores the
        // exact list visit, including its page and reading position.
        event.preventDefault();
        event.stopPropagation();
        if (video && !desktop && link.hash === "#replies" && event.target.closest("[data-post-dock]")) {
          if (!split && !leavingSheet.current) {
            setMore(false);
            setHidden(false);
            setThread({ key: postKey, open: true });
            history.pushState({ ...history.state, archiveComments: postKey }, "", location.href);
          }
          return;
        }
        const navigate = () => {
          if (link.href === startUrl.current) return dismiss();
          startUrl.current = null;
          dismiss(true);
          router.replace(link.getAttribute("href"));
        };
        if (split) {
          // Remove the drawer entry before replacing the viewer entry.
          afterSheet.current = navigate;
          return closeSheet();
        }
        navigate();
      }}
      onCancel={(e) => {
        if (e.target !== dialog.current) return;
        e.preventDefault();
        if (cleanup?.reviewing) return;
        if (split) closeSheet();
        else if (more) setMore(false);
        else dismiss();
      }}
      onKeyDown={(e) => {
        if (split) return;
        if (controlsHidden && e.key === "Tab") setHidden(false);
        if (
          e.defaultPrevented ||
          cleanup?.reviewing ||
          e.target.closest("input,video") ||
          e.target.closest("dialog") !== dialog.current
        )
          return;
        if (
          vertical &&
          (e.key === "ArrowUp" || e.key === "ArrowDown") &&
          !e.target.closest("aside,[data-controls],[data-rates]")
        ) {
          e.preventDefault();
          vertical.change(e.key === "ArrowDown" ? 1 : -1);
        }
        if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
          e.preventDefault();
          step(e.key === "ArrowRight" ? 1 : -1);
        }
      }}
    >
      <div
        className={styles.stage + " relative flex min-w-0 flex-1 flex-col" + (split ? " mt-[env(safe-area-inset-top)] overflow-hidden rounded-lg" : "")}
        style={split ? { height: "var(--video-height)" } : undefined}
      >
        {markError && !controlsHidden && (
          <p
            role="alert"
            className="pointer-events-none absolute inset-x-4 top-[calc(64px+env(safe-area-inset-top))] z-20 mx-auto w-fit max-w-[90%] rounded-2xl bg-black/80 px-4 py-2 text-sm text-white"
          >
            {markError}
          </p>
        )}
        <div
          inert={controlsHidden || split}
          aria-hidden={controlsHidden || split}
          className={
            "pointer-events-none absolute inset-x-0 top-0 z-20 flex items-center gap-1 p-3 pt-[calc(12px+env(safe-area-inset-top))] max-[899px]:px-5 sm:gap-2 [&>a]:pointer-events-auto [&>button]:pointer-events-auto [&>dialog]:pointer-events-auto motion-safe:transition-opacity motion-safe:duration-150 " +
            (controlsHidden || split ? "opacity-0" : "")
          }
        >
          <button
            type="button"
            aria-label="关闭媒体"
            className={control}
            onClick={dismiss}
          >
            <Icon
              icon={desktop ? "lucide:x" : "lucide:arrow-left"}
              size={desktop ? 20 : 23}
            />
          </button>
          <span
            aria-live="polite"
            className={
              single && !desktop
                ? "sr-only"
                : "rounded-full bg-black/60 px-2 py-1 text-xs tabular-nums"
            }
          >
            {video ? "视频" : "图片"}　{index + 1} / {items.length}
          </span>
          <div className="flex-1" />
          {(desktop || !actions) && (
            <MediaPostActions post={post} onRemoved={afterRemoval} />
          )}
          {!admin && !pollGallery && !!url && (desktop || more) && (
            <PersonalDelete key={item.id} media={item} className={control} />
          )}
          {!!url && (desktop || more || !single || zoom) && (
            <>
              {admin && !video && canBlock && !post?.repostAuthor && (desktop || more) && (
                <ImageRule key={item.id} item={item} />
              )}
              {!video && (
                <button
                  aria-label={zoom ? "还原图片" : "放大图片"}
                  className={control}
                  onClick={toggle}
                >
                  <Icon icon={zoom ? "lucide:zoom-out" : "lucide:zoom-in"} />
                </button>
              )}
              {(desktop || (more && !video)) && (
                <a
                  download
                  href={downloadUrl(url)}
                  aria-label="下载当前媒体"
                  title="下载当前媒体"
                  className={control}
                >
                  <Icon icon="lucide:download" />
                </a>
              )}
            </>
          )}
          {!desktop && !!url && (
            <button
              className={control}
              aria-label="更多媒体操作"
              aria-expanded={more}
              onClick={() => setMore((value) => !value)}
            >
              <Icon icon="lucide:ellipsis-vertical" size={22} />
            </button>
          )}
          {panel && (
            <button
              className={control}
              aria-label={collapsed ? "显示帖子" : "隐藏帖子"}
              aria-expanded={!collapsed}
              onClick={() => setCollapsed((v) => !v)}
            >
              <Icon
                icon={
                  collapsed ? "lucide:chevrons-left" : "lucide:chevrons-right"
                }
              />
            </button>
          )}
        </div>
        <div
          className={
            "relative flex min-h-0 flex-1 items-center justify-center overflow-hidden " +
            (zoom || pinched
              ? "touch-auto"
              : pullToClose || vertical
                ? "touch-pinch-zoom"
                : "touch-pan-y touch-pinch-zoom")
          }
        >
          <MediaTrack
            {...{ index, zoom, step, pullToClose, split }}
            vertical={vertical && { ...vertical, dismiss }}
            count={items.length}
          >
            {[index - 1, index, index + 1].map((i) => {
              const slide = items[i];
              if (!slide) return null;
              const active = i === index;
              return (
                <div
                  key={(clipKey(post) || "") + "-" + slide.id}
                  inert={!active}
                  aria-hidden={!active}
                  className="absolute top-0 size-full"
                  style={vertical?.photos
                    ? { top: i * 100 + "%" }
                    : { left: i * 100 + "%" }}
                >
                  {slide.kind !== "video" ? (
                    <Photograph
                      item={slide}
                      zoom={active && zoom}
                      {...{ toggle, dismiss }}
                      onTap={() => {
                        if (more) setMore(false);
                        else setHidden((value) => !value);
                      }}
                    />
                  ) : active ? (
                    <ArchiveVideo
                      item={slide}
                      playback={playback?.[i]}
                      viewer={{
                        hidden: controlsHidden,
                        split,
                        setHidden,
                        settings: more,
                        setSettings: setMore,
                        postHref: post?.id ? postEventUrl(post) : null,
                      }}
                    />
                  ) : (
                    <div className="grid size-full place-items-center bg-black">
                      <Icon icon="lucide:play" size={36} />
                    </div>
                  )}
                  {active && video && dock}
                </div>
              );
            })}
          </MediaTrack>
          {vertical && !vertical.photos && desktop && !controlsHidden && (
            <div className="absolute right-3 bottom-24 z-10 flex flex-col gap-3">
              {[-1, 1].map(
                (d) =>
                  (d < 0
                    ? vertical.prev
                    : vertical.next || vertical.hasMore) && (
                    <button
                      key={d}
                      type="button"
                      disabled={d > 0 && !vertical.next && vertical.busy}
                      aria-label={d < 0 ? "上一个视频" : "下一个视频"}
                      className={control}
                      onClick={() => vertical.change(d)}
                    >
                      <Icon
                        icon={d < 0 ? "lucide:arrow-up" : "lucide:arrow-down"}
                      />
                    </button>
                  ),
              )}
            </div>
          )}
          {vertical &&
            !controlsHidden && !split &&
            !vertical.next &&
            vertical.hasMore &&
            (vertical.busy || vertical.error) && (
              <button
                className="absolute top-16 z-10 rounded-full bg-black/75 px-4 py-2 text-[13px]"
                disabled={vertical.busy}
                onClick={() => vertical.change(1)}
              >
                {vertical.busy ? "正在查找下一个视频…" : "读取失败，重试"}
              </button>
            )}
          {[-1, 1].map(
            (d) =>
              !controlsHidden && !split &&
              items[index + d] && (
                <button
                  key={d}
                  type="button"
                  aria-label={d < 0 ? "上一个媒体" : "下一个媒体"}
                  onClick={() => step(d)}
                  className={
                    control +
                    " absolute top-1/2 z-10 -translate-y-1/2 " +
                    (d < 0 ? "left-3" : "right-3")
                  }
                >
                  <Icon
                    icon={d < 0 ? "lucide:arrow-left" : "lucide:arrow-right"}
                  />
                </button>
              ),
          )}
        </div>
        {dock ? (
          !video && dock
        ) : actions ? (
          <div
            inert={controlsHidden}
            aria-hidden={controlsHidden}
            className="mx-auto flex w-full shrink-0 items-center justify-between px-4 pb-[env(safe-area-inset-bottom)] h-[calc(48px+env(safe-area-inset-bottom))] max-w-[390px] min-[900px]:max-w-[576px] aria-hidden:opacity-0 motion-safe:transition-opacity motion-safe:duration-150"
            onClick={(e) => {
              if (e.target.closest('a[href^="/posts/"]')) dismiss(true);
            }}
          >
            {actions}
          </div>
        ) : (
          item.alt && (
            <p aria-hidden={controlsHidden} className="max-h-24 overflow-y-auto px-4 py-3 text-center text-sm wrap-anywhere aria-hidden:invisible">
              {item.alt}
            </p>
          )
        )}
      </div>
      {(panel || visited) && (
        <aside
          ref={side}
          hidden={desktop ? collapsed : !split}
          aria-label="帖子和回复"
          className={desktop
            ? "w-[350px] shrink-0 cursor-default overflow-y-auto overscroll-contain border-l border-line bg-canvas text-content [scrollbar-gutter:stable]"
            : styles.sheet + " absolute inset-x-0 bottom-0 overflow-y-auto overscroll-contain rounded-t-2xl bg-canvas pb-[env(safe-area-inset-bottom)] text-content"}
          style={!desktop ? { top: "calc(var(--video-height) + env(safe-area-inset-top) + 10px)" } : undefined}
        >
          {!desktop && <ReplySheetHandle close={closeSheet} />}
          <PostPanelContent
            key={postKey}
            post={post}
            close={() => dismiss(true)}
            actions={sideActions}
          />
        </aside>
      )}
    </dialog>
  );
}
