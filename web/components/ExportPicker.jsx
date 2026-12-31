"use client";

import { useEffect, useRef, useState } from "react";
import { mutate, useResource } from "./client";
import Icon from "./Icon";
import { AuthorName, Avatar, ErrorBox, Loading } from "./Shared";
import { button, dialogStyle, iconButton, muted, primary } from "./styles";

const maxAuthors = 20;

// One explicit submit path for the profile, history, retry and batch picker.
// Merely opening or ticking a row never starts a job.
export default function ExportPicker({ author, regenerate = false, close, onSubmitted }) {
  const ref = useRef(null);
  const sending = useRef(false);
  const [term, setTerm] = useState("");
  const [revision, reload] = useState(0);
  const [selected, setSelected] = useState([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const accounts = useResource(author ? null : "/accounts", revision);
  useEffect(() => {
    const dialog = ref.current;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  const query = term.trim().replace(/^@/, "").toLowerCase();
  const matches = author ? [author] : accounts.data?.accounts.filter(
    (a) =>
      a.id && a.count !== 0 &&
      (!query || [a.handle, a.name, a.alias].some((s) => typeof s === "string" && s.toLowerCase().includes(query))),
  );

  function dismiss() {
    if (!sending.current) close();
  }

  async function confirm() {
    if (sending.current || !selected.length) return;
    sending.current = true;
    setBusy(true);
    setError("");
    const data = { confirm: true, ...(regenerate ? { regenerate: true } : {}) };
    try {
      if (selected.length === 1) {
        const job = await mutate("/accounts/" + encodeURIComponent(selected[0]) + "/exports", "POST", data);
        onSubmitted({ exports: [job], reused: Number(job.state === "succeeded") });
      } else {
        onSubmitted(await mutate("/exports", "POST", { ...data, accounts: selected }));
      }
    } catch (e) {
      setError(e.message);
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }
  return (
    <dialog
      ref={ref}
      aria-label="新建离线包"
      className={dialogStyle + " flex-col open:flex max-[359px]:p-3"}
      onCancel={(e) => {
        e.preventDefault();
        dismiss();
      }}
      onClick={(e) => {
        if (e.target !== ref.current) return;
        const box = e.target.getBoundingClientRect();
        if (e.clientX < box.left || e.clientX > box.right || e.clientY < box.top || e.clientY > box.bottom)
          dismiss();
      }}
    >
      <div className="mb-2 flex shrink-0 items-center gap-3">
        <button type="button" aria-label="关闭" className={iconButton} onClick={dismiss} disabled={busy}>
          <Icon icon="lucide:x" />
        </button>
        <h2 className="text-xl font-bold">{regenerate ? "重新生成离线包" : "新建离线包"}</h2>
        {!author && <span className="ml-auto text-sm tabular-nums text-secondary" aria-live="polite">
          已选 {selected.length}/{maxAuthors}
        </span>}
      </div>
      <p className={muted + " leading-5"}>
        {regenerate ? "将为所选作者生成新包，旧包仍可下载至过期。" :
          "每位作者单独生成一个 ZIP，已有有效包将直接复用。"}
        仅包含已归档的帖子和媒体。
      </p>
      {!author && (
      <label className="my-3 flex shrink-0 items-center gap-2 rounded-full bg-surface px-4 focus-within:ring-2 focus-within:ring-accent">
        <Icon icon="lucide:search" size={18} className="text-secondary" />
        <input
          type="search"
          className="min-w-0 flex-1 bg-transparent py-2.5 outline-none!"
          placeholder="搜索名字或 @用户名"
          aria-label="搜索归档作者"
          value={term}
          onChange={(e) => setTerm(e.target.value)}
        />
      </label>
      )}
      {error && <ErrorBox text={error} />}
      <div className="-mx-2 min-h-0 overflow-y-auto overscroll-contain" aria-label="可选作者">
        {accounts.error ? (
          <ErrorBox text={accounts.error} retry={() => reload((n) => n + 1)} />
        ) : !matches ? (
          <Loading />
        ) : !matches.length ? (
          <p className="p-4 text-secondary">没有匹配且已有帖子的作者</p>
        ) : matches.map((a) => {
          const checked = selected.includes(a.id);
          return (
            <label key={a.id} className="relative flex min-h-16 cursor-pointer items-center gap-3 rounded-xl px-2 py-2.5 hover:bg-hover has-checked:bg-accent/5 has-disabled:opacity-50 has-focus-visible:outline-2 has-focus-visible:outline-accent has-focus-visible:-outline-offset-2">
              <input
                type="checkbox"
                aria-label={"选择 " + (a.name || a.handle || a.id) + (a.handle ? " @" + a.handle : "")}
                className="absolute inset-0 z-10 size-full cursor-pointer opacity-0 disabled:cursor-default"
                checked={checked}
                disabled={busy || (!checked && selected.length >= maxAuthors)}
                onChange={() => setSelected((list) => list.includes(a.id) ? list.filter((id) => id !== a.id) :
                  list.length < maxAuthors ? [...list, a.id] : list)}
              />
              <Avatar author={a} />
              <span className="min-w-0 flex-1">
                <b className="block truncate"><AuthorName author={a} /></b>
                <span className="block truncate text-sm text-secondary">
                  {a.handle ? "@" + a.handle : a.id}
                  {a.count != null && " · " + a.count + " 条"}
                </span>
              </span>
              <span className={"grid size-[22px] shrink-0 place-items-center rounded-full " +
                (checked ? "bg-accent text-white" : "border-2 border-outline")}>
                {checked && <Icon icon="lucide:check" size={16} strokeWidth={3} />}
              </span>
            </label>
          );
        })}
      </div>
      <div className="mt-3 flex shrink-0 items-center justify-between gap-2 border-t border-line pt-3">
        <button type="button" className={button} disabled={busy} onClick={dismiss}>取消</button>
        <button type="button" className={primary + " disabled:cursor-default disabled:opacity-45"}
          disabled={busy || selected.length === 0} onClick={confirm}>
          {busy ? "提交中…" : "确认生成" + (selected.length ? " " + selected.length + " 个离线包" : "")}
        </button>
      </div>
    </dialog>
  );
}
