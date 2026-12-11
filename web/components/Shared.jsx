"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import Icon from "./Icon";
import { button, primary, textButton } from "./styles";
import { localMedia, mutate } from "./client";

export function Avatar({ author, small = false }) {
  const url = localMedia(author.avatar);
  const [failed, setFailed] = useState(null);
  return (
    <span
      className={
        "grid shrink-0 place-items-center overflow-hidden bg-[#e6e2f5] font-semibold text-[#51438b] [&_img]:size-full [&_img]:object-cover " +
        (small
          ? "size-8 rounded-[9px] text-sm"
          : "size-[38px] rounded-full text-[17px]")
      }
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
    <p className="p-3.5 text-sm text-dim" role="status">
      正在读取归档…
    </p>
  );
}
export function ErrorBox({ text, retry }) {
  return (
    <div
      className="mt-3 flex flex-wrap items-center gap-2 rounded-lg bg-rose-50 px-3 py-2 text-[13px] wrap-anywhere text-rose-800"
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
    <div className="flex min-h-[335px] flex-col items-center justify-center border-b border-stroke bg-white px-5 py-10 text-center rail:min-h-[365px] [&>h2]:text-[21px] [&>h2]:font-semibold [&>h2]:tracking-tight [&>p]:mt-2 [&>p]:mb-[18px] [&>p]:max-w-[31em] [&>p]:text-sm [&>p]:text-dim">
      <div
        className="relative isolate mb-2 h-[131px] w-[202px]"
        aria-hidden="true"
      >
        <div className="absolute inset-0 bg-[radial-gradient(#c3bcd8_1px,transparent_1px)] bg-size-[11px_11px] mask-[radial-gradient(ellipse,black_23%,transparent_72%)]" />
        <div className="absolute top-[103px] left-11 h-3 w-[115px] rounded-[50%] bg-[#3a365a24] blur-[5px]" />
        <div className="absolute top-[38px] left-[50px] h-[65px] w-[100px] -skew-y-7 -rotate-3 rounded-[5px] border border-[#7664a9] bg-[#7567ab] before:absolute before:-top-[7px] before:-left-px before:h-3 before:w-[37px] before:rounded-t-[5px] before:bg-[#7567ab] before:content-['']" />
        <div className="absolute top-8 left-[58px] h-[66px] w-20 -rotate-[10deg] rounded border border-[#d7ba8e] bg-[#edce98]" />
        <div className="absolute top-[35px] left-[68px] h-[66px] w-20 rotate-[5deg] rounded border border-[#c0b8d3] bg-[#faf7ff] p-2 [&_i]:my-[3px] [&_i]:block [&_i]:h-0.5 [&_i]:w-3/5 [&_i]:bg-[#d5cbdf]">
          <i />
          <i />
          <i />
        </div>
        <div className="absolute top-[58px] left-[52px] flex h-[50px] w-[103px] -skew-x-[9deg] -rotate-[4deg] items-end justify-end rounded-t-sm rounded-b-lg border border-[#9280ba] bg-linear-140 from-[#b3a2db] to-[#9e8ac8] px-2 py-1 text-[#65558b] shadow-[inset_0_2px_0_#d2c5eb]">
          <Icon icon="lucide:layers" size={20} strokeWidth={1.5} />
        </div>
      </div>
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

function MediaContent({ item, full }) {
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
      <span className="grid size-full content-center justify-items-center gap-1.5 bg-[#e1ddec] text-[13px] text-[#564771]">
        <Icon icon="lucide:video" size={25} />
        <span>播放视频</span>
      </span>
    );
  return (
    <img
      src={url}
      alt={item.alt || "归档图片"}
      loading={full ? "eager" : "lazy"}
      onError={() => setFailed(true)}
    />
  );
}

const viewerButton =
  "grid size-11 shrink-0 place-items-center rounded-md bg-white/15 text-white hover:bg-white/25";

function Lightbox({ items, initial, close, canBlock }) {
  const [index, setIndex] = useState(initial);
  const dialog = useRef(null);
  const touch = useRef(null);
  const [rule, setRule] = useState({});
  const [busy, setBusy] = useState(false);
  const step = (n) => setIndex((i) => (i + n + items.length) % items.length);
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
      className="m-0 h-dvh max-h-dvh w-screen max-w-full flex-col border-0 bg-[#211d2a] p-0 text-white open:flex [&::backdrop]:bg-[#211d2a]"
      ref={dialog}
      aria-label="媒体查看器"
      onCancel={(event) => {
        event.preventDefault();
        dismiss();
      }}
      onClick={(event) => {
        if (event.target === dialog.current) dismiss();
      }}
      onKeyDown={(event) => {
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
        <button
          aria-label="关闭媒体"
          className={viewerButton}
          onClick={dismiss}
        >
          <Icon icon="lucide:x" />
        </button>
      </div>
      <div
        className="relative flex min-h-0 flex-1 touch-pan-y items-center justify-center"
        onTouchStart={(e) => {
          touch.current =
            e.touches.length === 1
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
              " absolute top-1/2 left-1 z-10 -translate-y-1/2 rail:left-3"
            }
            onClick={() => step(-1)}
          >
            <Icon icon="lucide:chevron-left" />
          </button>
        )}
        <div className="grid size-full min-h-0 place-items-center [&>img]:size-full [&>img]:min-h-0 [&>img]:object-contain [&>video]:size-full [&>video]:min-h-0 [&>video]:object-contain">
          <MediaContent key={item.id} item={item} full />
        </div>
        {items.length > 1 && (
          <button
            aria-label="下一个媒体"
            className={
              viewerButton +
              " absolute top-1/2 right-1 z-10 -translate-y-1/2 rail:right-3"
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

export function MediaGrid({ items, canBlock = false }) {
  const [index, setIndex] = useState(null);
  if (!items?.length) return null;
  return (
    <div
      className="mt-3 grid grid-cols-2 gap-[3px] overflow-hidden rounded-lg data-[count=1]:grid-cols-1"
      data-count={Math.min(items.length, 4)}
    >
      {items.slice(0, 4).map((item, i) => (
        <button
          type="button"
          className="relative grid aspect-[1.9] max-h-[390px] min-w-0 place-items-center overflow-hidden bg-[#eeedf3] text-dim focus-visible:-outline-offset-4 [&>img]:size-full [&>img]:object-cover"
          key={item.id}
          aria-label={`查看${item.kind === "video" ? "视频" : "图片"} ${i + 1}`}
          onClick={() => setIndex(i)}
        >
          <MediaContent item={item} />
          {i === 3 && items.length > 4 && (
            <span className="absolute inset-0 grid place-items-center bg-[#332b4a9c] text-xl text-white">
              +{items.length - 4}
            </span>
          )}
        </button>
      ))}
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
