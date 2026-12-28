"use client";

import { useRef } from "react";
import { dialogStyle, iconButton } from "./styles";
import Icon from "./Icon";

export function ArchiveDialog({ name, close, children }) {
  const ref = useRef(null);
  return (
    <dialog
      ref={(el) => {
        ref.current = el;
        if (el && !el.open) el.showModal();
      }}
      aria-label={name}
      onCancel={close}
      onClose={close}
      onClick={(e) => {
        if (e.target === ref.current) {
          const box = ref.current.getBoundingClientRect();
          if (
            e.clientX < box.left ||
            e.clientX > box.right ||
            e.clientY < box.top ||
            e.clientY > box.bottom
          )
            ref.current.close();
        }
      }}
      className={
        name === "备份帖子"
          ? dialogStyle + " sm:!w-[600px] sm:!mt-[10dvh]"
          : name === "归档统计"
            ? "fixed inset-0 m-auto max-h-[90dvh] w-[min(96vw,560px)] overflow-y-auto overscroll-contain rounded-2xl border border-line bg-canvas text-content shadow-2xl"
            : dialogStyle
      }
    >
      <div
        className={
          name === "归档统计"
            ? "sticky top-0 z-10 flex min-h-14 items-center justify-center border-b border-line bg-canvas/95 px-4 backdrop-blur"
            : "mb-4 flex items-center gap-2"
        }
      >
        <button
          className={
            iconButton + (name === "归档统计" ? " absolute right-3" : "")
          }
          aria-label={"关闭" + name}
          onClick={() => ref.current.close()}
        >
          <Icon icon="lucide:x" />
        </button>
        <h2
          className={
            name === "归档统计"
              ? "text-[17px] font-bold"
              : "text-xl font-extrabold"
          }
        >
          {name}
        </h2>
      </div>
      {children}
    </dialog>
  );
}
