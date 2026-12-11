"use client";

import Link from "next/link";
import { useRef, useState } from "react";
import Icon from "./Icon";
import { Avatar } from "./Shared";
import { button, dialogStyle, iconButton, primary } from "./styles";

export function AuthorCard({ author }) {
  const ref = useRef(null);
  const [origin, setOrigin] = useState(null);
  if (!author.id) return <b className="truncate">{author.name}</b>;
  return (
    <>
      <button
        type="button"
        className="min-w-0 truncate text-left font-bold hover:underline"
        aria-label={author.name + "的作者资料"}
        onClick={(e) => {
          const r = e.currentTarget.getBoundingClientRect();
          setOrigin({
            left: Math.max(8, Math.min(innerWidth - 308, r.left)),
            top: Math.max(8, Math.min(innerHeight - 250, r.bottom + 4)),
          });
          ref.current.showModal();
        }}
      >
        {author.name}
      </button>
      <dialog
        ref={ref}
        aria-label="作者资料"
        className="fixed m-0 w-[min(300px,95vw)] rounded-2xl border border-line bg-canvas p-4 text-content shadow-xl"
        style={origin || {}}
        onClick={(e) => {
          if (e.target === ref.current) {
            const b = e.currentTarget.getBoundingClientRect();
            if (
              e.clientX < b.left ||
              e.clientX > b.right ||
              e.clientY < b.top ||
              e.clientY > b.bottom
            )
              ref.current.close();
          }
        }}
      >
        <div className="flex items-start justify-between">
          <Avatar author={author} large />
          <button
            className={iconButton}
            aria-label="关闭作者资料"
            onClick={() => ref.current.close()}
          >
            <Icon icon="lucide:x" size={16} />
          </button>
        </div>
        <h2 className="mt-3 text-[17px] font-bold">{author.name}</h2>
        {author.handle && <p className="text-secondary">@{author.handle}</p>}
        {author.bio && (
          <p className="mt-2 text-sm whitespace-pre-wrap wrap-anywhere">
            {author.bio}
          </p>
        )}
        <div className="mt-4 flex gap-2">
          <Link
            className={primary}
            href={"/search?author=" + encodeURIComponent(author.id)}
          >
            搜索此作者
          </Link>
          <Link
            className={button}
            href={"/authors/" + encodeURIComponent(author.id)}
          >
            作者主页
          </Link>
        </div>
      </dialog>
    </>
  );
}

export function PostMenu({ id, detail }) {
  const ref = useRef(null);
  function close() {
    ref.current.close();
  }
  const target = "/posts/" + encodeURIComponent(id);
  return (
    <>
      <button
        className={iconButton + " -my-1 size-7"}
        onClick={() => ref.current.showModal()}
        aria-label="更多帖子操作"
        title="更多操作"
      >
        <Icon icon="lucide:ellipsis" size={18} />
      </button>
      <dialog ref={ref} aria-label="帖子操作" className={dialogStyle}>
        <div className="mb-3 flex items-center justify-between">
          <h2 className="font-bold">帖子操作</h2>
          <button
            className={iconButton}
            aria-label="关闭帖子操作"
            onClick={close}
          >
            <Icon icon="lucide:x" size={16} />
          </button>
        </div>
        <div className="grid gap-2">
          {!detail && (
            <Link className={button} href={target} onClick={close}>
              打开帖子
            </Link>
          )}
          <Link
            className={button}
            onClick={() => {
              close();
              if (detail) {
                const history = document.getElementById("versions");
                if (history) history.open = true;
              }
            }}
            href={target + "#versions"}
          >
            查看历史版本
          </Link>
        </div>
      </dialog>
    </>
  );
}
