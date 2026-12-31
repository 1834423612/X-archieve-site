"use client";

import {
  createContext,
  createRef,
  useContext,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import Icon from "./Icon";
import { mediaSurface } from "./mediaSurface";
import { enterView } from "./reading-position";
import ArchiveVideo from "./ArchiveVideo";
import MediaViewer, { MediaPostActions } from "./MediaViewer";
import { clipKey } from "./Repost";
import { useInlineCleanup } from "./InlineCleanup";
import { localMedia } from "./client";
import useMediaAvailability, { mediaIssueLabel, mediaStatusLabel, previewErrorLabel } from "./useMediaAvailability";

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
      controlsList="nodownload"
      draggable={false}
      playsInline
      muted
      aria-hidden="true"
      onError={onError}
      className="pointer-events-none absolute inset-0 size-full bg-black object-cover"
    />
  );
}

function Thumbnail({
  item,
  index,
  open,
  tile,
  stacked,
  single,
  style,
  selecting,
  managed,
}) {
  const url = localMedia(item.url);
  const [failed, setFailed] = useState(null);
  const video = item.kind === "video";
  const seconds = Math.floor(item.duration || 0);
  return (
    <button
      type="button"
      {...mediaSurface}
      inert={selecting}
      data-rail-photo={!tile && !single && !video ? "" : undefined}
      aria-label={"查看" + (video ? "视频" : "图片") + " " + (index + 1)}
      onClick={() => open(index)}
      className={
        "relative grid shrink-0 snap-start snap-always place-items-center overflow-hidden bg-surface text-secondary select-none [-webkit-touch-callout:none] focus-visible:-outline-offset-4 " +
        (tile
          ? "size-full"
          : single
            ? "max-w-full min-h-24 rounded-2xl"
            : "rounded-lg pointer-fine:data-rail-photo:cursor-grab pointer-fine:data-rail-photo:active:cursor-grabbing")
      }
      style={style}
    >
      {!url || failed === url ? (
        <span className="flex max-w-full flex-col items-center gap-1 px-2 py-3 text-center text-sm leading-5 wrap-anywhere">
          <Icon icon="lucide:image-off" />
          {url ? previewErrorLabel() : mediaStatusLabel(item)}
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
              ? "max-h-[510px] w-full object-contain [-webkit-touch-callout:none] [-webkit-user-drag:none]"
              : "absolute inset-0 size-full object-cover [-webkit-touch-callout:none] [-webkit-user-drag:none]"
          }
        />
      )}
      {tile && stacked && !selecting && (
        <span
          className={
            "absolute top-2 text-white drop-shadow " +
            (managed ? "right-11" : "right-2")
          }
        >
          <Icon icon="lucide:layers" size={19} />
        </span>
      )}
      {!tile && (
        <span className="pointer-events-none absolute inset-0 rounded-[inherit] border border-content/15" />
      )}
    </button>
  );
}

// Slides have different widths. The final ones can share a single end stop.
function stops(el) {
  const max = Math.max(0, el.scrollWidth - el.clientWidth);
  const origin = el.firstElementChild.offsetLeft;
  return Array.from(el.children, (child) =>
    Math.min(max, child.offsetLeft - origin),
  );
}

function nearest(points, left) {
  return points.reduce((best, point) =>
    Math.abs(point - left) < Math.abs(best - left) ? point : best,
  );
}

function usePhotoDrag(rail) {
  useEffect(() => {
    const el = rail.current;
    let active;
    let blockClick = false;

    function down(e) {
      if (active || !e.isPrimary) return;
      blockClick = false;
      const button = e.target.closest("[data-rail-photo]");
      if (
        !button ||
        e.pointerType !== "mouse" ||
        e.button !== 0 ||
        el.scrollWidth <= el.clientWidth
      )
        return;

      const { pointerId, clientX, clientY, timeStamp } = e;
      const left = el.scrollLeft;
      const points = stops(el);
      const anchor = nearest(points, left);
      let dragging = false;
      active = new AbortController();
      const { signal } = active;
      button.setPointerCapture(pointerId);

      function move(event) {
        if (event.pointerId !== pointerId) return;
        const dx = clientX - event.clientX;
        const dy = clientY - event.clientY;
        if (!dragging) {
          if (Math.max(Math.abs(dx), Math.abs(dy)) < 6) return;
          blockClick = true;
          if (Math.abs(dy) > Math.abs(dx)) return;
          dragging = true;
          el.style.scrollSnapType = "none";
        }
        el.scrollTo({ left: left + dx, behavior: "instant" });
      }

      function finish(event) {
        if (event.pointerId !== undefined && event.pointerId !== pointerId)
          return;
        if (event.type === "keydown" && event.key !== "Escape") return;
        active.abort();
        active = undefined;
        if (button.hasPointerCapture(pointerId))
          button.releasePointerCapture(pointerId);
        if (!dragging) return;
        let target = anchor;
        if (event.type === "pointerup") {
          const distance = el.scrollLeft - left;
          const flick =
            Math.abs(distance) >= 24 &&
            Math.abs(distance) > (event.timeStamp - timeStamp) * 0.45;
          target = nearest(points, el.scrollLeft);
          if (target === anchor && (flick || Math.abs(distance) >= 64)) {
            target =
              (distance > 0
                ? points.find((x) => x > anchor)
                : points.findLast((x) => x < anchor)) ?? anchor;
          }
        }
        el.style.removeProperty("scroll-snap-type");
        el.scrollTo({
          left: target,
          behavior: event.type === "pointerup" ? "auto" : "instant",
        });
      }

      el.addEventListener("pointermove", move, { signal });
      for (const type of ["pointerup", "pointercancel", "lostpointercapture"])
        el.addEventListener(type, finish, { signal });
      window.addEventListener("keydown", finish, { signal });
      window.addEventListener("blur", finish, { signal });
    }

    function click(e) {
      if (!blockClick || !e.detail) return;
      blockClick = false;
      e.preventDefault();
      e.stopPropagation();
    }
    el.addEventListener("pointerdown", down);
    el.addEventListener("click", click, true);
    return () => {
      active?.abort();
      el.removeEventListener("pointerdown", down);
      el.removeEventListener("click", click, true);
    };
  }, [rail]);
}

function Carousel({ items, open, inset, playback, suspended, rail }) {
  usePhotoDrag(rail);
  const [edges, setEdges] = useState({ start: true, end: true, index: 0 });
  const photos = items.every((item) => item.kind !== "video");
  const group = items.map((item) => item.id).join(",");
  useLayoutEffect(() => {
    const el = rail.current;
    const key = "gallery-" + group;
    const memory = enterView().fields;
    const index = memory.get(key);
    if (index > 0 && index < el.childElementCount)
      el.scrollTo({ left: stops(el)[index], behavior: "instant" });
    function save() {
      const points = stops(el);
      memory.set(key, points.indexOf(nearest(points, el.scrollLeft)));
    }
    el.addEventListener("scrollend", save);
    return () => {
      el.removeEventListener("scrollend", save);
      if (el.clientWidth && el.childElementCount) save();
    };
  }, [rail, group]);
  useEffect(() => {
    const el = rail.current;
    let points = [];
    function update() {
      const left = el.scrollLeft;
      const start = left <= 1;
      const end = left + el.clientWidth >= el.scrollWidth - 1;
      const index = start ? 0 : end ? points.length - 1 : points.indexOf(nearest(points, left));
      setEdges((prev) =>
        prev.start === start && prev.end === end && prev.index === index
          ? prev : { start, end, index },
      );
    }
    function measure() {
      if (!el.clientWidth || !el.childElementCount) return;
      points = stops(el);
      update();
    }
    measure();
    const resize = new ResizeObserver(measure);
    resize.observe(el);
    const scroll = () => { if (points.length) update(); };
    el.addEventListener("scroll", scroll, { passive: true });
    return () => {
      resize.disconnect();
      el.removeEventListener("scroll", scroll);
    };
  }, [items, rail]);
  function position(index) {
    const el = rail.current;
    el.scrollTo({ left: stops(el)[index] });
  }
  function move(dir) {
    const el = rail.current;
    const starts = stops(el);
    const target =
      dir === 1
        ? starts.find((x) => x > el.scrollLeft + 2)
        : starts.reverse().find((x) => x < el.scrollLeft - 2);
    el.scrollTo({ left: target ?? (dir === 1 ? el.scrollWidth : 0) });
  }
  // X aligns the leading image with the text. Scrolling can extend to the column edges.
  // Leave the next photo visible. Bound the crop for unusual aspect ratios
  // and give even the final pair distinct snap positions. Mixed rails keep
  // the full player width so the seek and mute controls remain usable.
  const widest = Math.max(...items.map(ratio));
  const height = photos ? Math.min(79, 70 / Math.min(1.8, widest)) : 100 / Math.max(1, widest);
  return (
    <div className="@container">
      {photos && (
        <div role="group" aria-label="图片位置" className="-mt-2 -ml-1 flex w-fit max-w-full items-center">
          {items.map((item, index) => (
            <button
              type="button"
              key={item.id}
              aria-label={"定位到图片 " + (index + 1)}
              aria-current={edges.index === index}
              onClick={() => position(index)}
              className="group/photo flex h-5 min-w-0 items-center justify-center px-0.5 first:pl-1"
            >
              <span className="h-1 w-3 rounded-full bg-secondary/35 group-aria-current/photo:w-[22px] group-aria-current/photo:bg-content/65 group-hover/photo:bg-content/75 motion-safe:transition-[width,background-color]" />
            </button>
          ))}
        </div>
      )}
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
              width: (photos ? Math.max(55, Math.min(70, height * ratio(item))) : height * ratio(item)) + "cqw",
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
                (photos ? "pointer-coarse:hidden " : "") + (prev ? (inset === "feed" ? "left-[66px]" : "left-3") : "right-3")
              }
            >
              <Icon icon={prev ? "lucide:arrow-left" : "lucide:arrow-right"} />
            </button>
          );
        })}
      </div>
      {items.map((item, index) =>
        !localMedia(item.url) &&
        ["unavailable", "failed", "too_large", "missing", "paused", "retrying"].includes(item.status) && (
          <button
            key={item.id}
            type="button"
            onClick={() => position(index)}
            className={"mt-1 flex min-h-6 items-center gap-1.5 text-left text-[13px] leading-5 hover:underline " +
              (item.status === "retrying" ? "text-secondary" : "text-danger")}
          >
            <Icon icon="lucide:circle-alert" size={15} />
            第 {index + 1} 项 · {mediaIssueLabel(item.issue) || mediaStatusLabel(item)}
          </button>
        ),
      )}
    </div>
  );
}

// Only an open viewer needs the full list. Appending a page or changing
// its loading state must not re-render every existing timeline card.
export const TimelineMedia = createContext(null);

function GridViewer({ inFeed, ...view }) {
  const feed = useContext(TimelineMedia);
  return <MediaViewer {...view} videoFeed={inFeed ? feed : undefined} />;
}

export default function MediaGrid({
  items: originals,
  canBlock = false,
  tile = false,
  post,
  actions,
  sideActions,
  inset,
  inFeed,
}) {
  const cleanup = useInlineCleanup();
  const [viewer, setViewer] = useState(null);
  const index = viewer?.index ?? null;
  const items = useMediaAvailability(originals);
  const rail = useRef(null);
  const viewed = useRef(null);
  const onIndexChange = useCallback((position) => {
    viewed.current = position;
  }, []);
  const open = useCallback((position, returnUrl) => {
    viewed.current = position;
    setViewer((previous) => ({
      index: position,
      returnUrl,
      // Returning to the originating card must reset its vertical clip selection.
      session: (previous?.session ?? 0) + 1,
    }));
  }, []);
  // A removed card unmounts its dialog. Its surviving neighbor can inherit
  // the same history entry without a simulated click or another back step.
  const resume = useCallback(
    (node) => {
      if (!node) return;
      function receive(e) {
        e.preventDefault();
        open(e.detail.index, e.detail.returnUrl);
      }
      node.addEventListener("archive:resume-media", receive);
      return () => node.removeEventListener("archive:resume-media", receive);
    },
    [open],
  );
  function close() {
    const el = rail.current;
    const last = viewed.current;
    if (el?.children[last]) {
      el.scrollTo({ left: stops(el)[last], behavior: "instant" });
      if (el.contains(document.activeElement))
        el.children[last].focus({ preventScroll: true });
    }
    setViewer(null);
  }
  const playback = useMemo(
    () =>
      originals?.map((item) => (item.kind === "video" ? createRef() : null)),
    [originals],
  );
  if (!items?.length || cleanup?.isRemoved(post?.id)) return null;
  const first = items[0];
  const managed = !!(cleanup && post?.id);
  const selecting = tile && managed && cleanup.active;
  const checked = selecting && cleanup.has(post.id);
  return (
    <div
      ref={inFeed && managed ? resume : undefined}
      data-media-post={inFeed && managed ? clipKey(post) : undefined}
      className={tile
        ? "relative size-full"
        : inset === "feed" ? "mt-3 min-w-0" : "mt-3 min-w-0 cursor-default"}
      data-count={items.length}
      // The feed rail extends 64px under the avatar column. Let its blank
      // padding reach PostCard, which already excludes buttons and dialogs.
      // A quote or tile belongs to a different navigation target.
      onClick={inset === "feed" ? undefined : (e) => e.stopPropagation()}
    >
      {tile ? (
        <Thumbnail
          item={first}
          index={0}
          open={open}
          tile
          stacked={items.length > 1}
          selecting={selecting}
          managed={managed}
        />
      ) : items.length > 1 ? (
        <Carousel
          {...{ items, open, inset, playback, rail }}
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
                ? "min(100%, " + 510 * ratio(first) + "px)"
                : "100%",
            aspectRatio: first.width && first.height ? ratio(first) : undefined,
          }}
        />
      )}
      {tile &&
        managed &&
        (selecting ? (
          <button
            type="button"
            role="checkbox"
            aria-checked={checked}
            aria-label={
              "选择整条帖子，" +
              (post.text || post.id) +
              "，" +
              items.length +
              " 个附件"
            }
            className="absolute inset-0 z-10 size-full text-white transition-colors focus-visible:-outline-offset-4 aria-checked:bg-accent/25 aria-checked:ring-[3px] aria-checked:ring-accent aria-checked:ring-inset"
            onClick={() => cleanup.toggle(post)}
          >
            <span
              className={
                "absolute top-2 right-2 grid size-6 place-items-center rounded-full border-2 border-white shadow-sm " +
                (checked ? "bg-accent" : "bg-black/40")
              }
            >
              {checked && (
                <Icon icon="lucide:check" size={16} strokeWidth={3} />
              )}
            </span>
          </button>
        ) : (
          <MediaPostActions post={post} tile />
        ))}
      {index !== null && items[index] && (
        <GridViewer
          key={viewer.session}
          {...{
            items,
            canBlock,
            post,
            actions,
            sideActions,
            playback,
            inFeed,
            onIndexChange,
          }}
          initial={index}
          returnUrl={viewer.returnUrl}
          close={close}
        />
      )}
    </div>
  );
}
