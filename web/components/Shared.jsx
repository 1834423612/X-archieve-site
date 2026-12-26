"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import Icon from "./Icon";
import { button, primary, textButton } from "./styles";
import { localMedia, mutate } from "./client";

export function Avatar({ author, small = false, large = false }) {
  const url = localMedia(author.avatar);
  const colors = [
    "#0067a2",
    "#167258",
    "#af4363",
    "#6851a3",
    "#84521d",
    "#33547c",
  ];
  const tone =
    Array.from(String(author.id || author.name || "?")).reduce(
      (n, c) => n + c.codePointAt(0),
      0,
    ) % colors.length;

  const [failed, setFailed] = useState(null);
  return (
    <span
      className={
        "grid shrink-0 place-items-center overflow-hidden rounded-full bg-avatar font-bold text-white [&_img]:size-full [&_img]:object-cover " +
        (large
          ? "size-full text-[clamp(28px,6vw,48px)]"
          : small
            ? "size-8 text-sm"
            : "size-10 text-[17px]")
      }
      style={{ backgroundColor: colors[tone] }}
      aria-hidden="true"
    >
      {url && failed !== url ? (
        <img alt="" src={url} onError={() => setFailed(url)} />
      ) : (
        Array.from(author.name || author.handle || "?")[0]
      )}
    </span>
  );
}

export function Loading() {
  return (
    <p className="flex justify-center p-5 text-accent" role="status">
      <span className="size-6 animate-spin rounded-full border-[3px] border-accent/20 border-t-accent" />
      <span className="sr-only">正在读取归档…</span>
    </p>
  );
}
export function ErrorBox({ text, retry }) {
  return (
    <div
      className="mt-3 flex flex-wrap items-center gap-2 rounded-lg bg-danger/10 px-3 py-2 text-[13px] wrap-anywhere text-danger"
      role="alert"
    >
      <span>{text}</span>
      {retry && (
        <button type="button" className={textButton} onClick={retry}>
          重试
        </button>
      )}
    </div>
  );
}

export function Empty({ title, info, manage = false, clear }) {
  return (
    <div className="mx-auto max-w-[384px] px-8 py-10 [&>h2]:text-[30px] [&>h2]:leading-9 [&>h2]:font-extrabold [&>p]:mt-2 [&>p]:mb-6 [&>p]:text-secondary">
      <h2>{title}</h2>
      <p>{info}</p>
      {manage && (
        <Link href="/manage" className={primary}>
          <Icon icon="lucide:plus" size={16} />
          添加归档
        </Link>
      )}
      {clear && (
        <Link className={button} href={clear}>
          清除筛选
        </Link>
      )}
    </div>
  );
}

function MediaContent({ item, full, onZoom, zoom }) {
  const url = localMedia(item.url);
  const [failed, setFailed] = useState(false);
  if (!url || failed)
    return (
      <span className="grid content-center justify-items-center gap-1.5 text-[13px]">
        <Icon icon="lucide:image-off" size={23} />
        {failed ? "媒体读取失败" : "媒体尚未保存"}
      </span>
    );
  if (item.kind === "video")
    return full ? (
      <video
        key={url}
        src={url}
        aria-label={item.alt || "归档视频"}
        controls
        playsInline
        preload="metadata"
        onError={() => setFailed(true)}
      />
    ) : (
      <>
        <video
          className="absolute inset-0 size-full object-cover"
          muted
          playsInline
          preload="metadata"
          src={url + "#t=0.1"}
          aria-hidden="true"
        />
        <span className="relative grid size-11 place-items-center rounded-full border-2 border-white bg-accent text-white shadow-sm">
          <Icon icon="lucide:play" fill="currentColor" size={21} />
        </span>
      </>
    );
  return (
    <img
      src={url}
      alt={item.alt || "归档图片"}
      loading={full ? "eager" : "lazy"}
      onDoubleClick={onZoom}
      className={
        full ? (zoom ? "cursor-zoom-out" : "cursor-zoom-in") : undefined
      }
      onError={() => setFailed(true)}
    />
  );
}

const viewerButton =
  "grid size-11 shrink-0 place-items-center rounded-full bg-white/15 text-white hover:bg-white/25";

function Lightbox({ items, initial, close, canBlock }) {
  const [index, setIndex] = useState(initial);
  const dialog = useRef(null);
  const touch = useRef(null);
  const [rule, setRule] = useState({});
  const [busy, setBusy] = useState(false);
  const [zoom, setZoom] = useState(false);
  function step(n) {
    // The zoom or download button can disappear when switching items.
    // Move focus to a stable control before that happens.
    if (dialog.current) dialog.current.focus({ preventScroll: true });
    setZoom(false);
    setIndex((i) => (i + n + items.length) % items.length);
  }
  useEffect(() => {
    const el = dialog.current;
    if (!el.open) el.showModal();
    return () => {
      if (el.open) el.close();
    };
  }, []);
  const dismiss = () => {
    dialog.current?.close();
    close();
  };
  const item = items[index];
  async function block() {
    setBusy(true);
    try {
      await mutate(
        "/media/" + encodeURIComponent(item.id) + "/block",
        "POST",
        {},
      );
      setRule((old) => ({ ...old, [item.id]: { done: true } }));
    } catch (e) {
      setRule((old) => ({ ...old, [item.id]: { error: e.message } }));
    } finally {
      setBusy(false);
    }
  }
  return (
    <dialog
      className="m-0 h-dvh max-h-dvh w-screen max-w-full flex-col border-0 bg-black p-0 text-white open:flex [&::backdrop]:bg-black"
      ref={dialog}
      aria-label="媒体查看器"
      tabIndex={-1}
      onCancel={(event) => {
        event.preventDefault();
        dismiss();
      }}
      onClick={(event) => {
        if (event.target === dialog.current) dismiss();
      }}
      onKeyDown={(event) => {
        if (event.target.tagName === "VIDEO") return;
        if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
          event.preventDefault();
          step(event.key === "ArrowRight" ? 1 : -1);
        }
      }}
    >
      <div className="flex items-center justify-between px-5 py-3">
        <span aria-live="polite">
          {item.kind === "video" ? "视频" : "图片"}　{index + 1} /{" "}
          {items.length}
        </span>
        <div className="flex gap-2">
          {localMedia(item.url) && (
            <>
              {item.kind !== "video" && (
                <button
                  className={viewerButton}
                  aria-label={zoom ? "还原图片" : "放大图片"}
                  onClick={() => setZoom((v) => !v)}
                >
                  <Icon icon={zoom ? "lucide:zoom-out" : "lucide:zoom-in"} />
                </button>
              )}
              <a
                href={localMedia(item.url) + "?proxy=1"}
                download
                className={viewerButton}
                aria-label="下载当前媒体"
              >
                <Icon icon="lucide:download" />
              </a>
            </>
          )}
          <button
            aria-label="关闭媒体"
            className={viewerButton}
            onClick={dismiss}
          >
            <Icon icon="lucide:x" />
          </button>
        </div>
      </div>
      <div
        className={
          "relative flex min-h-0 flex-1 items-center justify-center " +
          (zoom ? "touch-auto" : "touch-pan-y")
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
        {items.length > 1 && (
          <button
            aria-label="上一个媒体"
            className={
              viewerButton +
              " absolute top-1/2 left-1 z-10 -translate-y-1/2 sm:left-3"
            }
            onClick={() => step(-1)}
          >
            <Icon icon="lucide:chevron-left" />
          </button>
        )}
        <div
          className={
            zoom
              ? "size-full overflow-auto [&>img]:h-[200%] [&>img]:w-[200%] [&>img]:max-w-none [&>img]:object-contain"
              : "grid size-full min-h-0 place-items-center [&>img]:size-full [&>img]:min-h-0 [&>img]:object-contain [&>video]:size-full [&>video]:min-h-0 [&>video]:object-contain"
          }
        >
          <MediaContent
            key={item.id}
            item={item}
            full
            zoom={zoom}
            onZoom={() => setZoom((v) => !v)}
          />
        </div>
        {items.length > 1 && (
          <button
            aria-label="下一个媒体"
            className={
              viewerButton +
              " absolute top-1/2 right-1 z-10 -translate-y-1/2 sm:right-3"
            }
            onClick={() => step(1)}
          >
            <Icon icon="lucide:chevron-right" />
          </button>
        )}
      </div>
      {canBlock && item.kind !== "video" && localMedia(item.url) && (
        <div className="flex flex-wrap items-center justify-center gap-2 px-4 py-2 text-xs">
          {rule[item.id]?.done ? (
            <span role="status">
              已设置。同一作者今后的相同图片将跳过保存。
            </span>
          ) : (
            <button
              className="rounded border border-white/40 px-3 py-2 hover:bg-white/10"
              disabled={busy}
              onClick={block}
            >
              今后跳过此作者的相同图片
            </button>
          )}
          {rule[item.id]?.error && (
            <span role="alert">{rule[item.id].error}</span>
          )}
        </div>
      )}
      {item.alt && (
        <p className="px-4 pt-2 pb-4 text-center text-[13px] wrap-anywhere">
          {item.alt}
        </p>
      )}
    </dialog>
  );
}

export function MediaGrid({ items, canBlock = false, tile = false }) {
  const [index, setIndex] = useState(null);
  if (!items?.length) return null;
  const count = tile ? 1 : Math.min(items.length, 4);
  const single = count === 1 && !tile;
  const box = tile
    ? "size-full"
    : count === 1
      ? "grid-cols-1"
      : count === 2
        ? "aspect-[16/9] grid-cols-2"
        : "aspect-[16/9] grid-cols-2 grid-rows-2";
  return (
    <div
      className={
        "grid gap-0.5 overflow-hidden " +
        box +
        (tile ? "" : " mt-3 rounded-2xl border border-outline/70")
      }
      data-count={count}
    >
      {items.slice(0, count).map((item, i) => {
        const natural = single && item.kind !== "video" && localMedia(item.url);
        return (
          <button
            type="button"
            key={item.id}
            className={
              "relative grid min-h-0 min-w-0 place-items-center overflow-hidden bg-surface text-secondary focus-visible:-outline-offset-4 [&>img]:w-full [&>img]:object-cover " +
              (natural
                ? "min-h-24 [&>img]:h-auto [&>img]:max-h-[610px]"
                : single
                  ? "aspect-video w-full"
                  : "size-full [&>img]:absolute [&>img]:h-full") +
              (count === 3 && i === 0 ? " row-span-2" : "")
            }
            aria-label={
              "查看" + (item.kind === "video" ? "视频" : "图片") + " " + (i + 1)
            }
            onClick={() => setIndex(i)}
          >
            <MediaContent item={item} />
            {tile && items.length > 1 && (
              <span className="absolute top-2 right-2 text-white drop-shadow">
                <Icon icon="lucide:layers" size={19} />
              </span>
            )}
            {i === 3 && items.length > 4 && (
              <span className="absolute inset-0 grid place-items-center bg-black/60 text-xl text-white">
                +{items.length - 4}
              </span>
            )}
          </button>
        );
      })}
      {index !== null && (
        <Lightbox
          canBlock={canBlock}
          items={items}
          initial={index}
          close={() => setIndex(null)}
        />
      )}
    </div>
  );
}
