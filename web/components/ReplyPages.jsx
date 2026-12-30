"use client";

import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { api } from "./client";
import { useInlineCleanup } from "./InlineCleanup";
import Icon from "./Icon";
import { forgetThread, prunePages } from "./reading-position";

const action =
  "flex min-h-12 w-full items-center justify-center gap-1.5 px-4 py-3 text-[15px] font-medium text-link transition-colors hover:bg-hover focus-visible:outline-offset-[-3px]";

// The initial expansion is explicit. Later pages load only as the reader
// approaches the end, with a keyboard/touch fallback and a single in-flight read.
function NextReplies({
  path,
  cursor,
  first,
  folded,
  append,
  revoked,
  reload,
  paused,
}) {
  const button = useRef(null);
  const pending = useRef(null);
  const [busy, setBusy] = useState(first);
  const [error, setError] = useState(null);
  const load = useCallback(async () => {
    if (pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setError(null);
    try {
      const url = new URL(path, location.origin);
      url.searchParams.set("replyCursor", cursor);
      const response = await api(url.pathname + url.search, {
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (!Array.isArray(response.replies) || response.replyCursor === cursor)
        throw new Error("回复列表暂时没有更新");
      append(folded, response);
    } catch (e) {
      if (controller.signal.aborted) return;
      if ([401, 403, 404, 410].includes(e.status)) {
        forgetThread(path);
        revoked(e);
      } else setError(e);
    } finally {
      if (!controller.signal.aborted) {
        pending.current = null;
        setBusy(false);
      }
    }
  }, [path, cursor, folded, append, revoked]);
  useEffect(() => {
    let active = true;
    if (first)
      queueMicrotask(() => {
        if (active) load();
      });
    return () => {
      active = false;
      pending.current?.abort();
      pending.current = null;
    };
  }, [first, load]);
  useEffect(() => {
    if (first || paused || busy || error) return;
    const element = button.current;
    const root = element.closest("aside") || window;
    function nearEnd() {
      const end =
        root === window
          ? window.innerHeight
          : root.getBoundingClientRect().bottom;
      const rect = element.getBoundingClientRect();
      if (rect.height && rect.top < end + 240 && rect.bottom > 0) load();
    }
    root.addEventListener("scroll", nearEnd, { passive: true });
    return () => root.removeEventListener("scroll", nearEnd);
  }, [busy, error, first, load, paused]);

  const stale = error?.status === 400;
  return (
    <div className="border-t border-line text-center" aria-busy={busy}>
      {error && (
        <p role="status" className="px-4 pt-3 text-sm text-secondary">
          {stale ? "回复列表已变更，请重新加载。" : "暂时无法加载回复。"}
        </p>
      )}
      <button
        ref={button}
        type="button"
        className={action}
        disabled={busy}
        onClick={stale ? reload : load}
      >
        {busy && (
          <Icon
            icon="lucide:loader-circle"
            size={17}
            className="motion-safe:animate-spin"
          />
        )}
        {busy
          ? "正在加载回复…"
          : stale
            ? "重新加载"
            : error
              ? "重试"
              : folded
                ? "加载更多折叠回复"
                : "加载更多回复"}
      </button>
    </div>
  );
}

function ReplyGroups({ path, head, memory, revoked, reload, empty, children }) {
  const [pages, setPages] = useState(() => memory?.replyPages || {});
  const cleanup = useInlineCleanup();
  const region = useId();
  const { open, normal, folded } = pages;
  const append = useCallback((isFolded, response) => {
    const group = isFolded ? "folded" : "normal";
    setPages((prev) => ({
      ...prev,
      [group]: {
        posts: [...(prev[group]?.posts || []), ...response.replies],
        cursor: response.replyCursor,
      },
    }));
  }, []);
  useLayoutEffect(() => {
    if (!memory) return;
    memory.replyPages = cleanup?.deleted.size
      ? {
          ...pages,
          normal: prunePages(normal, cleanup.deleted),
          folded: prunePages(folded, cleanup.deleted),
        }
      : pages;
  }, [memory, pages, normal, folded, cleanup?.deleted]);

  // Concurrent captures can move an edge across a boundary. Render one copy.
  const seen = new Set();
  const visible = (reply) => {
    if (seen.has(reply.id) || cleanup?.isRemoved(reply.id)) return false;
    seen.add(reply.id);
    return true;
  };
  const main = [...(head.replies || []), ...(normal?.posts || [])].filter(
    visible,
  );
  const extra = open ? (folded?.posts || []).filter(visible) : [];
  const more = normal ? normal.cursor : head.replyCursor;
  const moreFolded = folded ? folded.cursor : head.foldedReplyCursor;
  const next = { path, append, revoked, reload };
  return (
    <>
      {!!main.length && children(main)}
      {!main.length && !more && !head.foldedReplyCursor && empty}
      {more && (
        <NextReplies
          key={more}
          {...next}
          cursor={more}
          paused={open}
          first={false}
        />
      )}
      {head.foldedReplyCursor && (
        <div className="border-t border-line">
          <button
            type="button"
            className={action}
            aria-controls={region}
            aria-expanded={!!open}
            onClick={() =>
              setPages((value) => ({ ...value, open: !value.open }))
            }
          >
            {open ? "收起" : "显示"}可能的垃圾信息
            <span className="tabular-nums">· {head.foldedReplyCount}</span>
            <Icon
              icon="lucide:chevron-down"
              size={17}
              className={
                "motion-safe:transition-transform " + (open ? "rotate-180" : "")
              }
            />
          </button>
          <div
            id={region}
            hidden={!open}
            className="motion-safe:animate-[archive-reveal_160ms_ease-out]"
          >
            {open && (
              <>
                <p className="border-b border-line px-4 pb-3 text-center text-[13px] leading-5 text-secondary">
                  X 标记的回复及其跟帖
                </p>
                {!!extra.length && children(extra)}
                {moreFolded && (
                  <NextReplies
                    key={moreFolded}
                    {...next}
                    folded
                    cursor={moreFolded}
                    first={!folded}
                  />
                )}
                {!moreFolded && !extra.length && (
                  <p className="px-4 py-4 text-center text-sm text-secondary">
                    暂无可显示的回复。
                  </p>
                )}
              </>
            )}
          </div>
        </div>
      )}
    </>
  );
}

export default function ReplyPages(props) {
  const { path, head, resource } = props;
  const key = [
    path,
    resource?.generation,
    head.replyCursor,
    head.foldedReplyCursor,
  ].join("/");
  const record = resource?.view?.resources.get(path);
  return <ReplyGroups key={key} {...props} memory={record} />;
}
