"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { api, mutate } from "./client";
import { button, dialogStyle, muted, primary } from "./styles";
import { AuthorName, Loading } from "./Shared";
import { postByline, RepostHeader } from "./Repost";
import { formatBytes } from "./StorageUsage";

function matchesSelection(returned, ids) {
  return (
    Array.isArray(returned) &&
    returned.length === ids.length &&
    ids.every((id) => returned.includes(id))
  );
}

// Keep this dialog bound to one snapshot of the selection. A changed, missing
// or expired preview must never make the destructive action available.
export default function DeletionReview({
  path,
  author,
  selection,
  chooseMore,
  close,
  done,
}) {
  const dialog = useRef(null);
  const [proof, setProof] = useState(null);
  const [error, setError] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [attempt, retry] = useState(0);
  const ids = Array.from(selection.keys());

  useLayoutEffect(() => {
    const el = dialog.current;
    el.showModal();
    return () => el.close();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const requested = Array.from(selection.keys());
    let timer;
    async function request() {
      if (signal.aborted) return;
      try {
        const data = await api(path + "/preview", {
          method: "POST",
          body: JSON.stringify({ ids: requested }),
          signal,
        });
        if (signal.aborted) return;
        const remaining = Date.parse(data.expiresAt) - Date.now();
        if (
          !matchesSelection(data.ids, requested) ||
          !data.token ||
          ![
            data.sharedObjects,
            data.reclaimableObjects,
            data.reclaimableBytes,
            data.affectedExports,
          ].every((n) => Number.isSafeInteger(n) && n >= 0)
        )
          throw new Error("预览与选择不符，请重新预览。");
        if (!(remaining > 0)) throw new Error("预览已失效，请重新预览。");
        setProof(data);
        timer = setTimeout(
          () => setError("预览已失效，请重新预览。"),
          remaining,
        );
      } catch (e) {
        if (!signal.aborted) setError(e.message);
      }
    }
    queueMicrotask(request);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [path, selection, attempt]);

  async function remove() {
    if (!confirmed || !proof || busy || error) return;
    if (Date.parse(proof.expiresAt) <= Date.now()) {
      setError("预览已失效，请重新预览。");
      return;
    }
    setBusy(true);
    try {
      const result = await mutate(path + "/confirm", "POST", {
        ids,
        token: proof.token,
      });
      if (!matchesSelection(result.excluded, ids))
        throw new Error("返回的删除结果与选择不符，请刷新列表核对。");
      done(result);
    } catch (e) {
      setError(e.message);
      setBusy(false);
    }
  }

  return (
    <dialog
      ref={dialog}
      aria-label="核对删除内容"
      className={dialogStyle + " overscroll-contain"}
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) close();
      }}
    >
      <div className="flex items-center justify-between gap-1">
        <h2 className="text-xl font-extrabold">核对删除内容</h2>
        {chooseMore && !busy && proof && !error && (
          <button
            className="min-h-10 shrink-0 px-1 text-sm font-bold text-link hover:underline"
            type="button"
            onClick={chooseMore}
          >
            改为多选
          </button>
        )}
      </div>
      <p className="mt-2 wrap-anywhere">
        将从本站删除{" "}
        {author && (
          <>
            <b>
              <AuthorName author={author} wrap />
              {author.handle && " @" + author.handle}
            </b>{" "}
            的{" "}
          </>
        )}
        {ids.length} 条帖子及其全部版本。
      </p>
      {busy ? (
        <p role="status" className="mt-4">
          正在提交删除，请稍候…
        </p>
      ) : error ? (
        <div className="mt-3">
          <p role="alert" className="text-danger">
            {error}
          </p>
          <div className="mt-4 flex flex-wrap justify-end gap-2">
            <button onClick={close} className={button}>
              取消
            </button>
            <button
              className={primary}
              onClick={() => {
                setConfirmed(false);
                setProof(null);
                setError("");
                retry((n) => n + 1);
              }}
            >
              重新预览
            </button>
          </div>
        </div>
      ) : !proof ? (
        <>
          <Loading />
          <button onClick={close} className={button}>
            取消
          </button>
        </>
      ) : (
        <>
          <ul
            aria-label="将要删除的帖子"
            className="my-3 max-h-[25dvh] divide-y divide-line overflow-y-auto overscroll-contain border-y border-line text-sm"
          >
            {[...selection.values()].map((p) => {
              const byline = postByline(p).author;
              return (
                <li key={p.id} className="py-2">
                  <RepostHeader post={p} compact embedded />
                  {!author && byline && (
                    <div className="mb-0.5 truncate">
                      <b>
                        <AuthorName author={byline} />
                      </b>
                      {byline.handle && (
                        <span className="text-secondary">
                          {" "}
                          @{byline.handle}
                        </span>
                      )}
                    </div>
                  )}
                  {p.kind === "repost" && (
                    <p className="mb-1 text-danger">
                      {p.repostAuthor
                        ? "删除会移除本站保存的这条转帖记录。"
                        : "这是一条转帖。删除会移除本站的原帖和转帖记录。"}
                    </p>
                  )}
                  <p className="line-clamp-2 wrap-anywhere">
                    {p.text || p.article || "仅含媒体"}
                  </p>
                  <span className="text-xs text-secondary">
                    {p.id} · {p.media?.length || 0} 个附件
                  </span>
                </li>
              );
            })}
          </ul>
          <p className={muted}>
            保留 {proof.sharedObjects} 份共享文件，预计回收{" "}
            {proof.reclaimableObjects} 份文件（
            {formatBytes(proof.reclaimableBytes)}）。
          </p>
          {proof.affectedExports > 0 && (
            <p className="mt-2 text-sm text-danger">
              将撤销含这些帖子的 {proof.affectedExports} 个离线包的下载。
            </p>
          )}
          <p className="mt-2 text-sm">
            删除后会保留排除记录，后续采集将跳过这些帖子。此操作不影响原站。
          </p>
          <label className="my-3 flex min-h-11 cursor-pointer items-center gap-2 rounded-lg bg-surface p-3 text-sm font-medium">
            <input
              type="checkbox"
              className="size-5 shrink-0 accent-accent"
              checked={confirmed}
              onChange={(e) => setConfirmed(e.target.checked)}
            />
            我已核对这 {ids.length} 条帖子，了解删除无法撤销
          </label>
          <div className="flex flex-wrap justify-end gap-2">
            <button type="button" onClick={close} className={button}>
              取消
            </button>
            <button
              type="button"
              disabled={!confirmed}
              onClick={remove}
              className={
                button +
                " border-danger! text-danger! enabled:hover:bg-danger/10!"
              }
            >
              确认删除 {ids.length} 条
            </button>
          </div>
        </>
      )}
    </dialog>
  );
}
