"use client";

import { useRef, useState } from "react";
import { useSession } from "./SessionGate";
import { mutate } from "./client";
import Icon from "./Icon";
import { button, dialogStyle } from "./styles";

// Members remove one item from their own view. Global cleanup selections,
// previews, exclusions and storage operations are administrator-only.
export default function PersonalDelete({ post, media, className }) {
  const { user, admin } = useSession();
  const dialog = useRef(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const id = media ? media.id : post?.id;
  if (admin || !id || !(media ? user.canDeleteMedia : user.canDeletePost))
    return null;
  const label = media ? "删除此媒体" : "删除这条帖子";

  async function remove() {
    if (pending) return;
    setPending(true);
    try {
      await mutate((media ? "/media/" : "/posts/") + encodeURIComponent(id), "DELETE");
      // A media variant can appear in multiple posts or versions. Drop the
      // current reader snapshot and fetch the server-filtered list again.
      if (!media && location.pathname === "/posts/" + id) {
        location.replace("/");
      } else {
        if (history.state?.archiveMedia) {
          const state = { ...history.state };
          delete state.archiveMedia;
          history.replaceState(state, "", location.pathname + location.search);
        }
        location.reload();
      }
    } catch (e) {
      setPending(false);
      setError(e.message);
    }
  }
  return (
    <>
      <button
        type="button"
        className={className}
        aria-label={label}
        aria-haspopup="dialog"
        title={label}
        onClick={() => {
          setError("");
          dialog.current.showModal();
        }}
      >
        <Icon icon="lucide:trash-2" size={18} />
        {!media && label}
      </button>
      <dialog ref={dialog} className={dialogStyle + " text-left text-base font-normal"} aria-label={label}
        onClick={(event) => event.stopPropagation()}
        onKeyDown={(event) => event.stopPropagation()}
        onCancel={(event) => {
          event.stopPropagation();
          if (pending) event.preventDefault();
        }}>
        <h2 className="text-xl font-extrabold">{label}？</h2>
        <p className="mt-3 text-[15px] text-secondary">
          只从你的个人归档移除{media ? "当前媒体" : "这条帖子和它的标记"}，其他用户的归档不受影响。
        </p>
        <p className="mt-2 line-clamp-3 break-all">{media ? "媒体 " + id : post.text || "帖子 " + id}</p>
        {error && <p role="alert" className="mt-2 text-danger">{error}</p>}
        <div className="mt-5 flex justify-end gap-3">
          <button type="button" className={button} disabled={pending} onClick={() => dialog.current.close()}>取消</button>
          <button type="button" className={button + " text-danger!"} disabled={pending} onClick={remove}>
            {pending ? "正在删除…" : "确认删除"}
          </button>
        </div>
      </dialog>
    </>
  );
}
