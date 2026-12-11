"use client";

import { useRef, useState } from "react";
import Icon from "./Icon";
import { iconButton } from "./styles";

export default function Share({ post, toggle, busy }) {
  const dialog = useRef(null);
  const [notice, setNotice] = useState("");
  const [fallback, setFallback] = useState("");
  const action =
    "flex min-h-11 w-full items-center gap-3 rounded-lg px-3 text-sm hover:bg-surface";
  async function copy() {
    const url = new URL(
      "/posts/" + encodeURIComponent(post.id),
      window.location.origin,
    ).href;
    try {
      await navigator.clipboard.writeText(url);
      setNotice("本地链接已复制。");
    } catch {
      setFallback(url);
      setNotice("请选择并复制下面的本地链接。");
    }
  }
  return (
    <>
      <button
        className={iconButton}
        type="button"
        aria-label="分享帖子"
        onClick={() => {
          setNotice("");
          setFallback("");
          dialog.current.showModal();
        }}
      >
        <Icon icon="lucide:share-2" size={17} />
      </button>
      <dialog
        ref={dialog}
        aria-label="分享帖子"
        className="fixed inset-x-0 top-auto bottom-0 mx-auto mb-0 w-full max-w-sm rounded-t-2xl border border-line bg-canvas p-4 text-content sm:inset-y-0 sm:my-auto sm:rounded-xl"
        onClick={(e) => {
          if (e.target === dialog.current) dialog.current.close();
        }}
      >
        <div className="flex items-center justify-between">
          <h2 className="font-semibold">分享帖子</h2>
          <button
            type="button"
            className={iconButton}
            aria-label="关闭分享"
            onClick={() => dialog.current.close()}
          >
            <Icon icon="lucide:x" size={17} />
          </button>
        </div>
        <button className={action} type="button" onClick={copy}>
          <Icon icon="lucide:link" size={17} />
          复制本地链接
        </button>
        <button
          className={action}
          type="button"
          disabled={busy}
          onClick={async () => {
            if (await toggle("bookmarked")) dialog.current.close();
          }}
        >
          <Icon icon="lucide:bookmark" size={17} />
          {post.bookmarked ? "从书签移除" : "保存到书签"}
        </button>
        {notice && (
          <p role="status" className="mt-2 text-xs text-secondary">
            {notice}
          </p>
        )}
        {fallback && (
          <input
            className="mt-2 w-full rounded border border-line p-2"
            aria-label="本地链接"
            readOnly
            value={fallback}
            onFocus={(e) => e.target.select()}
          />
        )}
      </dialog>
    </>
  );
}
