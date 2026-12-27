"use client";

import Link from "next/link";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import ArchiveVideo from "./ArchiveVideo";
import { localMedia, mutate, dateLabel, useResource } from "./client";
import { Avatar, Loading, ErrorBox } from "./Shared";
import Icon from "./Icon";

const control =
  "grid size-9 shrink-0 place-items-center rounded-full bg-black/75 text-white backdrop-blur-sm hover:bg-zinc-800/95 focus-visible:outline-white";
const wide = "(min-width: 900px)";
const postUrl = (id) => "/posts/" + encodeURIComponent(id);

function PostPanel({ post, close, actions }) {
  const { data, error } = useResource(postUrl(post.id));
  const author = post.author;
  const metrics = post.metrics || {};
  return (
    <aside
      aria-label="帖子和回复"
      className="w-[350px] shrink-0 cursor-default overflow-y-auto overscroll-contain border-l border-line bg-canvas text-content"
    >
      <div className="border-b border-line px-4 pt-3">
        <div className="flex items-center gap-2">
          <Link
            href={
              author.id
                ? "/authors/" + encodeURIComponent(author.id)
                : postUrl(post.id)
            }
            onClick={close}
            className="flex min-w-0 flex-1 items-center gap-2"
          >
            <Avatar author={author} />
            <span className="min-w-0 leading-5">
              <b className="block truncate hover:underline">{author.name}</b>
              {author.handle && (
                <span className="block truncate text-secondary">
                  @{author.handle}
                </span>
              )}
            </span>
          </Link>
          <Link
            href={postUrl(post.id)}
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
        <Link
          href={postUrl(post.id)}
          onClick={close}
          className="my-4 block text-secondary hover:underline"
        >
          {dateLabel(post.createdAt, true)}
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
        <Loading />
      ) : data.replies?.length ? (
        data.replies.map((reply) => (
          <Link
            key={reply.id}
            href={postUrl(reply.id)}
            prefetch={false}
            onClick={close}
            className="flex gap-2 border-b border-line px-4 py-3 hover:bg-hover"
          >
            <Avatar author={reply.author} />
            <div className="min-w-0 flex-1 leading-5">
              <p className="truncate">
                <b>{reply.author.name}</b>{" "}
                <span className="text-secondary">
                  {reply.author.handle && "@" + reply.author.handle + " · "}
                  {dateLabel(reply.createdAt)}
                </span>
              </p>
              <p dir="auto" className="whitespace-pre-wrap wrap-anywhere">
                {reply.text}
              </p>
              {!!reply.media?.length && (
                <span className="text-link">
                  查看 {reply.media.length} 项媒体
                </span>
              )}
            </div>
          </Link>
        ))
      ) : (
        <p className="px-4 py-6 text-center text-sm text-secondary">
          暂无已归档回复
        </p>
      )}
      {data?.repliesTruncated && (
        <p className="p-4 text-sm text-secondary">
          仅展示前 500 条已归档回复。
        </p>
      )}
    </aside>
  );
}

function Photograph({ item, zoom, toggle, dismiss }) {
  const [failed, setFailed] = useState(false);
  const panel = useRef(null);
  const drag = useRef(null);
  const url = localMedia(item.url);
  useLayoutEffect(() => {
    const el = panel.current;
    if (!el || !zoom) return;
    el.scrollLeft = (el.scrollWidth - el.clientWidth) / 2;
    el.scrollTop = (el.scrollHeight - el.clientHeight) / 2;
  }, [zoom]);
  if (!url || failed)
    return (
      <span className="grid size-full place-items-center">
        {url ? "媒体读取失败" : "媒体尚未保存"}
      </span>
    );
  return (
    <div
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
      onDoubleClick={toggle}
      onClick={(e) => {
        if (zoom || e.target.tagName !== "IMG" || e.detail > 1) return;
        const img = e.target,
          box = img.getBoundingClientRect();
        if (!img.naturalWidth || !img.naturalHeight) return;
        const scale = Math.min(
          box.width / img.naturalWidth,
          box.height / img.naturalHeight,
        );
        if (
          Math.abs(e.clientX - box.left - box.width / 2) >
            (img.naturalWidth * scale) / 2 ||
          Math.abs(e.clientY - box.top - box.height / 2) >
            (img.naturalHeight * scale) / 2
        )
          dismiss();
      }}
      className={
        zoom
          ? "size-full cursor-grab overflow-auto overscroll-contain [scrollbar-width:none] active:cursor-grabbing"
          : "size-full cursor-default"
      }
    >
      <img
        src={url}
        alt={item.alt || "归档图片"}
        draggable={false}
        onError={() => setFailed(true)}
        className={
          "object-contain select-none " +
          (zoom ? "h-[200%] w-[200%] max-w-none" : "size-full")
        }
      />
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

export default function MediaViewer({
  items,
  initial,
  close,
  post,
  actions,
  sideActions,
  canBlock,
  playback,
}) {
  const [index, setIndex] = useState(initial);
  const [zoom, setZoom] = useState(false);
  const [desktop, setDesktop] = useState(() => matchMedia(wide).matches);
  const [collapsed, setCollapsed] = useState(false);
  const dialog = useRef(null);
  const touch = useRef(null);
  const [direction, setDirection] = useState(0);
  const startUrl = useRef(null);
  const closeRef = useRef(close);
  useLayoutEffect(() => {
    closeRef.current = close;
  }, [close]);
  const item = items[index];
  const video = item.kind === "video";
  const url = localMedia(item.url);
  const panel = !!post && desktop;
  const toggle = () => setZoom((z) => !z);
  function step(delta) {
    if (!items[index + delta]) return;
    dialog.current.focus({ preventScroll: true });
    setDirection(delta);
    setZoom(false);
    setIndex(index + delta);
  }
  useEffect(() => {
    const el = dialog.current;
    const media = matchMedia(wide);
    const resize = () => setDesktop(media.matches);
    media.addEventListener("change", resize);
    startUrl.current = location.href;
    const back = () => {
      el.close();
      startUrl.current = null;
      closeRef.current();
    };
    if (post?.id) {
      history.pushState(
        null,
        "",
        "#media-" + encodeURIComponent(post.id) + "-" + (initial + 1),
      );
      window.addEventListener("popstate", back);
    }
    el.showModal();
    return () => {
      media.removeEventListener("change", resize);
      window.removeEventListener("popstate", back);
      if (startUrl.current && location.hash.startsWith("#media-"))
        history.replaceState(null, "", startUrl.current);
      el.close();
    };
  }, [post?.id, initial]);
  useEffect(() => {
    if (post?.id && startUrl.current)
      history.replaceState(
        null,
        "",
        "#media-" + encodeURIComponent(post.id) + "-" + (index + 1),
      );
  }, [post?.id, index]);
  function dismiss(navigate = false) {
    dialog.current?.close();
    if (
      post?.id &&
      startUrl.current &&
      location.hash.startsWith("#media-") &&
      navigate !== true
    ) {
      startUrl.current = null;
      history.back();
    }
    close();
  }
  return (
    <dialog
      ref={dialog}
      tabIndex={-1}
      aria-label="媒体查看器"
      className="archive-viewer fixed inset-0 m-0 h-dvh max-h-dvh w-screen max-w-full cursor-default overflow-hidden border-0 bg-black/90 p-0 text-[15px] text-white open:flex [&::backdrop]:bg-black/40"
      onCancel={(e) => {
        e.preventDefault();
        dismiss();
      }}
      onKeyDown={(e) => {
        if (
          e.defaultPrevented ||
          e.target.closest("input,video") ||
          e.target.closest("dialog") !== dialog.current
        )
          return;
        if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
          e.preventDefault();
          step(e.key === "ArrowRight" ? 1 : -1);
        }
      }}
    >
      <div className="relative flex min-w-0 flex-1 flex-col">
        <div className="pointer-events-none absolute inset-x-0 top-0 z-20 flex items-center gap-1 p-3 sm:gap-2 [&>a]:pointer-events-auto [&>button]:pointer-events-auto">
          <button
            type="button"
            aria-label="关闭媒体"
            className={control}
            onClick={dismiss}
          >
            <Icon icon="lucide:x" />
          </button>
          <span
            aria-live="polite"
            className="rounded-full bg-black/60 px-2 py-1 text-xs tabular-nums"
          >
            {video ? "视频" : "图片"}　{index + 1} / {items.length}
          </span>
          <div className="flex-1" />
          {!!url && (
            <>
              {!video && canBlock && <ImageRule key={item.id} item={item} />}
              {!video && (
                <button
                  aria-label={zoom ? "还原图片" : "放大图片"}
                  className={control}
                  onClick={toggle}
                >
                  <Icon icon={zoom ? "lucide:zoom-out" : "lucide:zoom-in"} />
                </button>
              )}
              <a
                download
                href={url + "?proxy=1"}
                aria-label="下载当前媒体"
                title="下载当前媒体"
                className={control}
              >
                <Icon icon="lucide:download" />
              </a>
            </>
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
            (zoom ? "touch-auto" : "touch-pan-y touch-pinch-zoom")
          }
          onTouchStart={(e) => {
            touch.current =
              !zoom && e.touches.length === 1
                ? [e.touches[0].clientX, e.touches[0].clientY]
                : null;
          }}
          onTouchCancel={() => {
            touch.current = null;
          }}
          onTouchEnd={(e) => {
            if (!touch.current || !e.changedTouches.length) return;
            const [x, y] = touch.current;
            touch.current = null;
            const dx = e.changedTouches[0].clientX - x,
              dy = e.changedTouches[0].clientY - y;
            if (Math.abs(dx) > 45 && Math.abs(dx) > Math.abs(dy) * 1.25)
              step(dx < 0 ? 1 : -1);
          }}
        >
          <div
            key={item.id}
            style={{ "--slide-from": direction * 100 + "%" }}
            className="media-frame size-full min-h-0"
          >
            {video ? (
              <ArchiveVideo item={item} full playback={playback?.[index]} />
            ) : (
              <Photograph {...{ item, zoom, toggle, dismiss }} />
            )}
          </div>
          {[-1, 1].map(
            (d) =>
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
        {actions ? (
          <div
            className="mx-auto flex h-12 w-full max-w-[576px] shrink-0 items-center justify-between px-4"
            onClick={(e) => {
              if (e.target.closest('a[href^="/posts/"]')) dismiss(true);
            }}
          >
            {actions}
          </div>
        ) : (
          item.alt && (
            <p className="max-h-24 overflow-y-auto px-4 py-3 text-center text-sm wrap-anywhere">
              {item.alt}
            </p>
          )
        )}
      </div>
      {panel && !collapsed && (
        <PostPanel
          post={post}
          close={() => dismiss(true)}
          actions={sideActions}
        />
      )}
    </dialog>
  );
}
