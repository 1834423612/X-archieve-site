"use client";
import { useState } from "react";
import Icon from "./Icon";
import { actionIcon, menuItem, PostPopover } from "./PostMenus";
import { field } from "./styles";

export default function Share({ post, toggle, busy, size = 18, error, panel }) {
  const [notice, setNotice] = useState("");
  const [fallback, setFallback] = useState("");
  async function copy() {
    const url = new URL(
      "/posts/" + encodeURIComponent(post.id),
      window.location.origin,
    ).href;
    try {
      await navigator.clipboard.writeText(url);
      setFallback("");
      setNotice("本地链接已复制。");
    } catch {
      setFallback(url);
      setNotice("请选择并复制下面的本地链接。");
    }
  }
  return (
    <PostPopover
      name="分享帖子"
      label="分享帖子"
      trigger={
        <Icon icon={panel ? "lucide:share-2" : "lucide:upload"} size={size} />
      }
      triggerClass={actionIcon + " -mr-2"}
      onOpen={() => {
        setNotice("");
        setFallback("");
      }}
    >
      {(close) => (
        <>
          <button className={menuItem} type="button" onClick={copy}>
            <Icon icon={notice && !fallback ? "lucide:check" : "lucide:link"} />
            复制本地链接
          </button>
          <button
            className={menuItem}
            type="button"
            disabled={busy}
            onClick={async () => {
              if (await toggle("bookmarked")) close();
            }}
          >
            <Icon
              icon={
                post.bookmarked
                  ? "lucide:bookmark-minus"
                  : "lucide:bookmark-plus"
              }
            />
            {post.bookmarked ? "从书签移除" : "保存到书签"}
          </button>
          {notice && (
            <p role="status" className="px-4 pb-3 text-sm text-secondary">
              {notice}
            </p>
          )}
          {fallback && (
            <div className="px-4 pb-3">
              <input
                className={field}
                aria-label="本地链接"
                readOnly
                value={fallback}
                onFocus={(e) => e.target.select()}
              />
            </div>
          )}
          {error && (
            <p role="alert" className="px-4 pb-3 text-sm text-danger">
              {error}
            </p>
          )}
        </>
      )}
    </PostPopover>
  );
}
