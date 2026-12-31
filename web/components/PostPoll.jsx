"use client";

import { lazy, Suspense, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { dateLabel, localMedia } from "./client";
import Icon from "./Icon";
import { mediaSurface } from "./mediaSurface";
import useMediaAvailability, { mediaStatusLabel, previewErrorLabel } from "./useMediaAvailability";
import usePollResult from "./usePollResult";

// The viewer's desktop side panel can itself display polls. A poll gallery
// intentionally has no post panel or post actions.
const MediaViewer = lazy(() => import("./MediaViewer"));

function ChoiceImage({ item, src, label, open }) {
  const [broken, setBroken] = useState(null);
  if (!item && !src) return <span className="size-10 shrink-0" />;
  if (!src || src === broken) {
    const waiting = ["queued", "retrying", "downloading"].includes(item?.status);
    const status = src ? previewErrorLabel() : mediaStatusLabel(item);
    return (
      <span
        role="img"
        aria-label={label + " · " + status}
        title={status}
        className="grid size-10 shrink-0 place-items-center rounded bg-surface text-secondary"
      >
        <Icon icon={waiting ? "lucide:image" : "lucide:image-off"} size={17} />
      </span>
    );
  }
  return (
    <button
      type="button"
      {...mediaSurface}
      aria-label={"查看投票配图，" + label}
      aria-haspopup="dialog"
      onClick={(event) => {
        event.stopPropagation();
        open();
      }}
      className="pointer-events-auto relative z-10 size-10 shrink-0 cursor-zoom-in overflow-hidden rounded hover:brightness-90"
    >
      <img
        alt={item?.alt || label + "配图"}
        src={src}
        draggable={false}
        loading="lazy"
        decoding="async"
        onError={() => setBroken(src)}
        className="size-full object-cover [-webkit-touch-callout:none] [-webkit-user-drag:none]"
      />
    </button>
  );
}

const isCount = (n) => Number.isSafeInteger(n) && n >= 0;

function Results({ choices, totalVotes, endsAt, final, postId }) {
  const images = useMediaAvailability(choices.map((choice) => choice.imageMedia));
  const [gallery, setGallery] = useState(null);
  const photos = choices.map(({ label, image }, i) => {
    const item = images[i];
    const url = localMedia(item?.url) || localMedia(image);
    return url ? { id: i, kind: "image", url, alt: item?.alt || label + "配图" } : null;
  });
  const illustrated = photos.some(Boolean) || images.some(Boolean);
  function open(i) {
    // Freeze the visible ordering while other image downloads complete.
    const items = photos.filter(Boolean);
    setGallery({ items, initial: items.indexOf(photos[i]) });
  }
  const total = isCount(totalVotes)
    ? totalVotes
    : choices.every((c) => isCount(c.votes))
      ? choices.reduce((sum, c) => sum + c.votes, 0)
      : null;
  // The source may already have rounded percentages to one decimal place.
  // Round only for display, using the exact vote distribution when available.
  const shares = choices.map(({ votes, percentage }) => {
    if (total === 0) return 0;
    if (total && isCount(votes) && votes <= total) return (100 * votes) / total;
    return Number.isFinite(percentage) && percentage >= 0 && percentage <= 100
      ? percentage
      : null;
  });
  const highest = shares.every(Number.isFinite) ? Math.max(...shares) : 0;
  // An elapsed deadline cannot turn an earlier snapshot into a final count.
  const status = final === true
    ? "最终结果"
    : final === false
      ? "抓取时进行中"
      : "投票快照";

  return (
    <div role="group" aria-label="投票" dir="ltr" className="mt-4 space-y-1">
      {choices.map(({ label, votes }, i) => {
        const share = shares[i];
        return (
          <div key={i} className="flex items-center gap-1">
            {illustrated && (
              <ChoiceImage item={images[i]} src={photos[i]?.url} label={label} open={() => open(i)} />
            )}
            <div
              className="relative isolate flex min-h-9 min-w-0 flex-1 items-center justify-between gap-2 rounded-lg px-3 py-1.5 text-[length:calc(15px+var(--reading-adjust,0px))] leading-5 text-content"
              title={isCount(votes) ? votes.toLocaleString("zh-CN") + " 票" : undefined}
            >
              {share > 0 && (
                <span
                  aria-hidden="true"
                  className={
                    "absolute inset-y-0 left-0 -z-10 rounded-lg " +
                    (share === highest
                      ? "bg-accent/55 [[data-theme=dark]_&]:bg-accent/40"
                      : "bg-outline")
                  }
                  style={{ width: share + "%" }}
                />
              )}
              <span dir="auto" className="min-w-0 whitespace-pre-wrap wrap-anywhere">
                {label}
              </span>
              {share !== null ? (
                <span className="shrink-0 tabular-nums">{Math.round(share)}%</span>
              ) : isCount(votes) ? (
                <span className="shrink-0 tabular-nums">{votes.toLocaleString("zh-CN")} 票</span>
              ) : null}
            </div>
          </div>
        );
      })}
      {images.map((item, i) =>
        item && !photos[i] && !["queued", "downloading"].includes(item.status) && (
          <p key={i} className="flex items-center gap-1.5 text-[13px] text-secondary">
            <Icon icon="lucide:circle-alert" size={14} />
            选项 {i + 1} 配图 · {mediaStatusLabel(item)}
          </p>
        ),
      )}
      <div className="pt-1.5 text-[13px] leading-5 text-secondary">
        {total !== null && total.toLocaleString("zh-CN") + " 票 · "}
        {status}
        {endsAt && Number.isFinite(Date.parse(endsAt)) && final !== true && (
          <time dateTime={endsAt}> · 截至 {dateLabel(endsAt, true)}</time>
        )}
      </div>
      {gallery && createPortal(
        <Suspense fallback={null}>
          <MediaViewer
            {...gallery}
            pollGallery={"poll-" + (postId || "history")}
            close={() => setGallery(null)}
          />
        </Suspense>,
        document.body,
      )}
    </div>
  );
}

function LivePoll({ postId, poll }) {
  const ref = useRef(null);
  const current = usePollResult(postId, poll, ref);
  return <div ref={ref}><Snapshot poll={current} postId={postId} /></div>;
}

function Snapshot({ poll, postId }) {
  if (poll?.incomplete)
    return <div className="mt-3 text-[13px] text-secondary">投票 · 选项记录不完整</div>;
  if (!Array.isArray(poll?.choices) || poll.choices.length < 2 ||
      !poll.choices.every((c) => typeof c?.label === "string")) return null;
  return <Results {...poll} postId={postId} />;
}

export default function PostPoll({ poll, postId }) {
  if (!poll) return null;
  // Historical versions deliberately omit the post ID.
  if (poll.final !== true && /^[1-9]\d{0,31}$/.test(postId))
    return <LivePoll postId={String(postId)} poll={poll} />;
  return <Snapshot poll={poll} postId={postId} />;
}
