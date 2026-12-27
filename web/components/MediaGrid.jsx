"use client";

import { createRef, useEffect, useMemo, useRef, useState } from "react";
import Icon from "./Icon";
import ArchiveVideo from "./ArchiveVideo";
import MediaViewer from "./MediaViewer";
import { localMedia } from "./client";

function ratio(item) {
  return item.width > 0 && item.height > 0 ? item.width / item.height : 1;
}

// A media library can contain dozens of large videos. Only request preview
// frames as a tile approaches the visible part of the page or carousel.
function ClipPreview({ url, onError }) {
  const ref = useRef(null);
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (!entry.isIntersecting) return;
        setVisible(true);
        observer.disconnect();
      },
      { rootMargin: "180px" },
    );
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, []);
  return (
    <video
      ref={ref}
      src={visible ? url + "#t=0.1" : undefined}
      preload="metadata"
      playsInline
      muted
      aria-hidden="true"
      onError={onError}
      className="pointer-events-none absolute inset-0 size-full bg-black object-cover"
    />
  );
}

function Thumbnail({ item, index, open, tile, stacked, single, style }) {
  const url = localMedia(item.url);
  const [failed, setFailed] = useState(null);
  const video = item.kind === "video";
  const seconds = Math.floor(item.duration || 0);
  return (
    <button
      type="button"
      aria-label={"查看" + (video ? "视频" : "图片") + " " + (index + 1)}
      onClick={() => open(index)}
      className={
        "relative grid shrink-0 snap-start snap-always place-items-center overflow-hidden bg-surface text-secondary select-none focus-visible:-outline-offset-4 " +
        (tile
          ? "size-full"
          : single
            ? "max-w-full min-h-24 rounded-2xl"
            : "rounded-lg")
      }
      style={style}
    >
      {!url || failed === url ? (
        <span className="flex flex-col items-center gap-1 text-sm">
          <Icon icon="lucide:image-off" />
          {url ? "媒体读取失败" : "媒体尚未保存"}
        </span>
      ) : video ? (
        <>
          <ClipPreview url={url} onError={() => setFailed(url)} />
          <span className="absolute bottom-2 left-2 flex items-center gap-1 rounded bg-black/75 px-1 text-[13px] leading-5 text-white tabular-nums">
            <Icon icon="lucide:play" fill="currentColor" size={13} />
            {seconds > 0 &&
              Math.floor(seconds / 60) +
                ":" +
                String(seconds % 60).padStart(2, "0")}
          </span>
        </>
      ) : (
        <img
          alt={item.alt || "归档图片"}
          draggable={false}
          src={url}
          loading="lazy"
          decoding="async"
          onError={() => setFailed(url)}
          className={
            single
              ? "max-h-[610px] w-full object-contain"
              : "absolute inset-0 size-full object-cover"
          }
        />
      )}
      {tile && stacked && (
        <span className="absolute top-2 right-2 text-white drop-shadow">
          <Icon icon="lucide:layers" size={19} />
        </span>
      )}
      {!tile && (
        <span className="pointer-events-none absolute inset-0 rounded-[inherit] border border-content/15" />
      )}
    </button>
  );
}

function Carousel({ items, open, inset, playback, suspended }) {
  const rail = useRef(null);
  const [edges, setEdges] = useState({ start: true, end: true });
  useEffect(() => {
    const el = rail.current;
    const update = () => {
      const start = el.scrollLeft <= 1;
      const end = el.scrollLeft + el.clientWidth >= el.scrollWidth - 1;
      setEdges((prev) =>
        prev.start === start && prev.end === end ? prev : { start, end },
      );
    };
    const resize = new ResizeObserver(update);
    resize.observe(el);
    el.addEventListener("scroll", update, { passive: true });
    return () => {
      resize.disconnect();
      el.removeEventListener("scroll", update);
    };
  }, [items]);
  function move(dir) {
    const el = rail.current;
    const starts = Array.from(
      el.children,
      (child) => child.offsetLeft - el.firstElementChild.offsetLeft,
    );
    const target =
      dir === 1
        ? starts.find((x) => x > el.scrollLeft + 2)
        : starts.reverse().find((x) => x < el.scrollLeft - 2);
    el.scrollTo({ left: target ?? (dir === 1 ? el.scrollWidth : 0) });
  }
  // X aligns the leading image with the text. Scrolling can extend to the column edges.
  const height = 100 / Math.max(1, ...items.map(ratio));
  return (
    <div className="@container">
      <div
        className={
          "group/rail relative " +
          (inset === "feed"
            ? "-mr-4 -ml-16"
            : inset === "detail"
              ? "-mx-4"
              : "")
        }
      >
        <div
          ref={rail}
          role="group"
          aria-label="帖子媒体"
          className={
            "relative flex snap-x snap-mandatory gap-1 overflow-x-auto overscroll-x-contain [scrollbar-width:none] motion-safe:scroll-smooth [&::-webkit-scrollbar]:hidden " +
            (inset === "feed"
              ? "scroll-pl-16 pr-4 pl-16"
              : inset === "detail"
                ? "scroll-pl-4 px-4"
                : "")
          }
        >
          {items.map((item, index) => {
            const style = {
              width: height * ratio(item) + "cqw",
              height: height + "cqw",
            };
            return item.kind === "video" && localMedia(item.url) ? (
              <div
                key={item.id}
                className="shrink-0 snap-start snap-always overflow-hidden rounded-lg bg-black"
                style={style}
              >
                <ArchiveVideo
                  item={item}
                  compact
                  suspended={suspended}
                  playback={playback[index]}
                  onExpand={() => open(index)}
                />
              </div>
            ) : (
              <Thumbnail key={item.id} {...{ item, index, open, style }} />
            );
          })}
        </div>
        {[-1, 1].map((dir) => {
          const prev = dir === -1;
          if (prev ? edges.start : edges.end) return null;
          const label = prev ? "向左滚动媒体" : "向右滚动媒体";
          return (
            <button
              key={dir}
              type="button"
              aria-label={label}
              onClick={() => move(dir)}
              className={
                "absolute top-1/2 grid size-9 -translate-y-1/2 place-items-center rounded-full bg-black/75 text-white transition-opacity group-focus-within/rail:opacity-100 group-hover/rail:opacity-100 hover:bg-black/90 pointer-fine:opacity-0 " +
                (prev ? "left-3" : "right-3")
              }
            >
              <Icon icon={prev ? "lucide:arrow-left" : "lucide:arrow-right"} />
            </button>
          );
        })}
      </div>
    </div>
  );
}

export default function MediaGrid({
  items,
  canBlock = false,
  tile = false,
  post,
  actions,
  sideActions,
  inset,
}) {
  const [index, open] = useState(null);
  const playback = useMemo(
    () => items?.map((item) => (item.kind === "video" ? createRef() : null)),
    [items],
  );
  if (!items?.length) return null;
  const first = items[0];
  return (
    <div
      className={tile ? "size-full" : "mt-3 min-w-0 cursor-default"}
      data-count={items.length}
      onClick={(e) => e.stopPropagation()}
    >
      {tile ? (
        <Thumbnail
          item={first}
          index={0}
          open={open}
          tile
          stacked={items.length > 1}
        />
      ) : items.length > 1 ? (
        <Carousel
          {...{ items, open, inset, playback }}
          suspended={index !== null}
        />
      ) : first.kind === "video" ? (
        <ArchiveVideo
          item={first}
          playback={playback[0]}
          suspended={index !== null}
          onExpand={() => open(0)}
        />
      ) : (
        <Thumbnail
          item={first}
          index={0}
          open={open}
          single
          style={{
            width:
              first.width && first.height
                ? "min(100%, " + 610 * ratio(first) + "px)"
                : "100%",
            aspectRatio: first.width && first.height ? ratio(first) : undefined,
          }}
        />
      )}
      {index !== null && items[index] && (
        <MediaViewer
          {...{ items, canBlock, post, actions, sideActions }}
          playback={tile ? undefined : playback}
          initial={index}
          close={() => open(null)}
        />
      )}
    </div>
  );
}
