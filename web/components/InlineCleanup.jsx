"use client";

import {
  createContext,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useMemo,
  useState,
} from "react";
import { useRouter } from "next/navigation";
import { forgetPosts, hasPreviousView } from "./reading-position";
import DeletionReview from "./DeletionReview";
import Icon from "./Icon";
import { useSession } from "./SessionGate";

const Context = createContext(null);
const LIMIT = 100;

export function useInlineCleanup() {
  return useContext(Context);
}

// Handle activation before Next links, gallery buttons, polls, share menus
// and video surfaces. Portalled dialogs and explicit quote checkboxes keep
// their own target. Don't cancel pointerdown on touch: vertical scroll is native.
export function selectionEvents(cleanup, post) {
  if (!cleanup?.active) return {};
  function inside(e) {
    return e.currentTarget.contains(e.target) &&
      !e.target.closest("dialog,[data-select-post]");
  }
  function block(e) {
    if (!inside(e)) return false;
    e.stopPropagation();
    e.preventDefault();
    return true;
  }
  function stopPointer(e) {
    if (inside(e)) e.stopPropagation();
  }
  return {
    "data-selecting": true,
    onClickCapture(e) {
      if (block(e) && e.button === 0) cleanup.toggle(post);
    },
    onKeyDownCapture(e) {
      if (!inside(e)) return;
      if (e.key === "Enter" || e.key === " ") {
        if (block(e) && !e.repeat) cleanup.toggle(post);
      } else if (e.key !== "Tab" && e.key !== "Escape") {
        e.stopPropagation();
      }
    },
    onPointerDownCapture: stopPointer,
    onPointerOverCapture: stopPointer,
    onDragStartCapture: block,
    onAuxClickCapture: block,
    onContextMenuCapture: block,
  };
}

// If a visible row disappears, put the next surviving post in its place.
// Ignore tiles in the same row and leave the vertical offset unchanged there.
function upcomingPosition(ids) {
  const rows = Array.from(
    document.querySelectorAll("main article[data-post-id]"),
  );
  const first = rows.findIndex((el) => el.getBoundingClientRect().bottom > 54);
  if (first < 0) return;
  const next = rows.slice(first).find((el) => !ids.has(el.dataset.postId));
  if (!next) return;
  const top = rows[first].getBoundingClientRect().top;
  return { el: next, top: next === rows[first] ? top : Math.max(54, top) };
}

export function InlineCleanupProvider(props) {
  const { admin } = useSession();
  return admin ? <AdminCleanup {...props} /> : props.children;
}

function AdminCleanup({ children, focusedId, onRemoved, scope }) {
  const [selected, select] = useState(new Map());
  const [deleted, setDeleted] = useState(new Set());
  const [reviewing, setReview] = useState(null);
  const [notice, announce] = useState("");
  const anchor = useRef(null);
  const router = useRouter();
  const cancel = () => select(new Map());
  const current = useRef(scope);
  useLayoutEffect(() => {
    if (current.current === scope) return;
    current.current = scope;
    select(new Map());
    setDeleted(new Set());
    setReview(null);
    announce("");
    anchor.current = null;
  }, [scope]);
  useEffect(() => {
    if (!notice) return;
    const timeout = setTimeout(() => announce(""), 3500);
    return () => clearTimeout(timeout);
  }, [notice]);
  useEffect(() => {
    if (!selected.size) return;
    const keydown = (e) => {
      if (
        e.key !== "Escape" ||
        e.defaultPrevented ||
        document.querySelector("dialog[open]")
      )
        return;
      e.preventDefault();
      cancel();
    };
    window.addEventListener("keydown", keydown);
    return () => window.removeEventListener("keydown", keydown);
  }, [selected.size]);
  useLayoutEffect(() => {
    const position = anchor.current;
    anchor.current = null;
    if (position?.el.isConnected) {
      const diff = position.el.getBoundingClientRect().top - position.top;
      if (Math.abs(diff) > 1)
        window.scrollBy({ top: diff, behavior: "instant" });
    }
  }, [deleted]);
  function addPosts(posts) {
    const next = new Map(selected);
    for (const p of posts) {
      if (!p?.id || deleted.has(p.id)) return false;
      next.set(p.id, p);
    }
    if (next.size > LIMIT) {
      announce("每次最多选择 100 条帖子，请先处理已选内容。");
      return false;
    }
    announce("");
    select(next);
    return true;
  }
  function toggle(post) {
    if (!selected.has(post.id)) return addPosts([post]);
    const next = new Map(selected);
    next.delete(post.id);
    select(next);
  }
  function review(post, onSuccess) {
    const selection = post ? new Map([[post.id, post]]) : selected;
    if (
      !selection.size ||
      reviewing ||
      [...selection.keys()].some((id) => deleted.has(id))
    )
      return;
    setReview({ selection, onSuccess });
  }
  function removed(ids) {
    const gone = new Set(ids);
    anchor.current = upcomingPosition(gone);
    forgetPosts(ids);
    setDeleted((previous) => new Set([...previous, ...ids]));
    select((old) => new Map([...old].filter(([id]) => !gone.has(id))));
    setReview(null);
    announce("已删除 " + ids.length + " 条帖子，后续采集将跳过");
    onRemoved();
    if (focusedId && gone.has(focusedId)) {
      if (location.hash.startsWith("#media-")) {
        if (hasPreviousView()) history.go(-2);
        else router.replace("/");
      } else if (hasPreviousView()) router.back();
      else router.replace("/");
    }
  }
  const cleanup = useMemo(
    () => ({
      active: selected.size > 0,
      count: selected.size,
      reviewing: !!reviewing,
      has: (id) => selected.has(id),
      isRemoved: (id) => deleted.has(id),
      deleted,
      addPosts,
      toggle,
      review,
      removed,
      cancel,
    }),
    [selected, deleted, reviewing, focusedId, onRemoved, router, scope],
  );
  return (
    <Context.Provider value={cleanup}>
      {children}
      {selected.size > 0 && (
        <div className="pointer-events-none fixed inset-x-0 bottom-[calc(5.5rem+env(safe-area-inset-bottom))] z-40 flex justify-center px-3 min-[680px]:bottom-6">
          <div
            role="group"
            aria-live="polite"
            aria-label="已选帖子"
            className="pointer-events-auto flex min-h-14 w-full max-w-[430px] items-center justify-between gap-1 rounded-full border border-outline bg-canvas px-2 shadow-lg"
          >
            <button
              type="button"
              className="min-h-10 rounded-full px-3 text-sm text-secondary hover:bg-hover"
              onClick={cancel}
            >
              取消
            </button>
            <b className="text-sm text-content tabular-nums">
              已选 {selected.size} 条
            </b>
            <button
              type="button"
              className="flex min-h-10 items-center gap-1 rounded-full bg-danger px-3 text-sm font-bold text-white hover:brightness-90"
              onClick={() => review()}
            >
              <Icon icon="lucide:trash-2" size={16} />
              删除所选
            </button>
          </div>
        </div>
      )}
      {notice && (
        <div
          role="status"
          className={
            "archive-toast fixed left-1/2 z-50 w-max max-w-[94vw] -translate-x-1/2 rounded-xl bg-content px-4 py-3 text-sm text-canvas shadow-lg " +
            (selected.size ? "bottom-40" : "bottom-24")
          }
        >
          {notice}
        </div>
      )}
      {reviewing && (
        <DeletionReview
          path="/cleanup"
          selection={reviewing.selection}
          chooseMore={
            !selected.size && reviewing.selection.size === 1
              ? () => {
                  if (addPosts([...reviewing.selection.values()]))
                    setReview(null);
                }
              : undefined
          }
          close={() => setReview(null)}
          done={(result) => {
            try {
              reviewing.onSuccess?.(result.excluded);
            } finally {
              removed(result.excluded);
            }
          }}
        />
      )}
    </Context.Provider>
  );
}

export function PostCleanupButton({ post, quoted = false }) {
  const cleanup = useInlineCleanup();
  if (!cleanup || !post?.id) return null;
  const checked = cleanup.has(post.id);
  const label = cleanup.active
    ? checked
      ? "取消选择帖子"
      : "选择帖子"
    : quoted
      ? "删除引用的帖子"
      : "删除这条帖子";
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      data-select-post=""
      aria-pressed={cleanup.active ? checked : undefined}
      className={
        "inline-flex size-9 shrink-0 items-center justify-center rounded-full motion-safe:transition-colors pointer-coarse:size-10 " +
        (quoted ? "absolute right-1.5 top-1.5 " : "-my-2 -mr-1 ") +
        (cleanup.active
          ? checked
            ? "bg-link text-canvas hover:brightness-90"
            : "text-link hover:bg-accent/10"
          : "text-secondary hover:bg-danger/10 hover:text-danger")
      }
      onClick={(e) => {
        e.stopPropagation();
        cleanup.toggle(post);
      }}
    >
      <Icon
        icon={
          cleanup.active
            ? checked
              ? "lucide:circle-check"
              : "lucide:circle"
            : "lucide:trash-2"
        }
        size={cleanup.active ? 21 : 17}
      />
    </button>
  );
}
