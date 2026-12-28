"use client";

import { useLayoutEffect, useRef, useState } from "react";
import { AuthorPosts } from "./AuthorCleanup";
import { useInlineCleanup } from "./InlineCleanup";
import Icon from "./Icon";
import { useSession } from "./SessionGate";
import { AuthorIdentity } from "./Shared";
import { iconButton } from "./styles";

function AuthorDialog({ author, label, close }) {
  const dialog = useRef(null);
  const scroller = useRef(null);
  const cleanup = useInlineCleanup();
  useLayoutEffect(() => {
    const el = dialog.current;
    el.showModal();
    return () => el.close();
  }, []);

  return (
    <dialog
      ref={dialog}
      aria-label={label}
      className="fixed inset-0 m-auto max-h-dvh w-full max-w-[600px] flex-col overflow-hidden bg-canvas text-left text-[15px] leading-5 font-normal text-content shadow-2xl open:flex max-sm:h-dvh max-sm:max-w-full max-sm:pt-[env(safe-area-inset-top)] sm:max-h-[90dvh] sm:rounded-2xl"
      onCancel={(event) => {
        // Esc in the nested review must preserve the current selection.
        if (event.target !== event.currentTarget) return;
        event.preventDefault();
        close();
      }}
      onKeyDown={(event) => event.stopPropagation()}
      onClick={(event) => {
        event.stopPropagation();
        if (event.target !== event.currentTarget) return;
        const b = event.currentTarget.getBoundingClientRect();
        if (
          event.clientX < b.left ||
          event.clientX > b.right ||
          event.clientY < b.top ||
          event.clientY > b.bottom
        )
          close();
      }}
    >
      <header className="flex shrink-0 items-center gap-3 px-4 py-3">
        <AuthorIdentity author={author} stacked />
        <button
          type="button"
          className={iconButton}
          aria-label="关闭帖子清理"
          onClick={close}
        >
          <Icon icon="lucide:x" size={20} />
        </button>
      </header>
      <div
        ref={scroller}
        className="overflow-y-auto overscroll-contain pb-[env(safe-area-inset-bottom)]"
      >
        <AuthorPosts
          author={author}
          inline={{
            scroller,
            addPosts:
              cleanup &&
              ((posts) => {
                if (!cleanup.addPosts(posts)) return false;
                close();
                return true;
              }),
            done(result) {
              close();
              cleanup?.removed(result.excluded);
            },
          }}
        />
      </div>
    </dialog>
  );
}

export default function AuthorCleanupButton({ author }) {
  const { admin } = useSession();
  const [open, setOpen] = useState(false);
  if (!admin || !author?.id) return null;
  const name = author.handle
    ? "@" + author.handle.replace(/^@/, "")
    : author.name || author.id;
  const label = "清理 " + name + " 的帖子";
  return (
    <>
      <button
        type="button"
        className={iconButton + " relative border border-outline text-content"}
        title={label}
        aria-label={label}
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={(event) => {
          event.stopPropagation();
          setOpen(true);
        }}
      >
        <Icon icon="lucide:list-checks" size={18} />
      </button>
      {open && (
        <AuthorDialog
          key={author.id}
          author={author}
          label={label}
          close={() => setOpen(false)}
        />
      )}
    </>
  );
}
