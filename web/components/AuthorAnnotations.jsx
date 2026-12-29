"use client";

import { useEffect, useRef, useState } from "react";
import { ArchiveDialog } from "./ArchiveDialog";
import Icon from "./Icon";
import { menuItem } from "./PostMenus";
import { useAuthorAliases, useSession } from "./SessionGate";
import { Avatar } from "./Shared";
import { api, dateLabel, mutate } from "./client";
import { button, field, primary, textButton } from "./styles";

export function AnnotationActions({ author, close, open }) {
  const alias = useAuthorAliases()[author.id];
  if (!author.id) return null;
  return [
    ["alias", "pencil", alias ? "修改备注" : "设置备注"],
    ["history", "history", "资料历史"],
  ].map(([key, icon, text]) => (
    <button
      type="button"
      key={key}
      className={menuItem}
      onClick={() => {
        close();
        open(key);
      }}
    >
      <Icon icon={"lucide:" + icon} />
      {text}
    </button>
  ));
}

function AliasEditor({ author, close }) {
  const { setAuthorAlias } = useSession();
  const initial = useAuthorAliases()[author.id] || "";
  const [draft, setDraft] = useState(initial);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const form = useRef(null);
  async function save(event) {
    event.preventDefault();
    if (saving || draft.trim() === initial) return;
    setSaving(true);
    setError("");
    try {
      const result = await mutate(
        "/accounts/" + encodeURIComponent(author.id) + "/alias",
        "PUT",
        { alias: draft.trim() },
      );
      setAuthorAlias(result);
      if (form.current) close();
    } catch (e) {
      setError(e.message);
      setSaving(false);
    }
  }

  return (
    <form ref={form} onSubmit={save}>
      <div className="mb-5 flex items-center gap-3">
        <Avatar author={author} />
        <div className="min-w-0">
          <p className="truncate font-bold">{author.name}</p>
          {author.handle && (
            <p className="truncate text-secondary">@{author.handle}</p>
          )}
        </div>
      </div>
      <label className="block text-sm font-bold">
        备注昵称
        <input
          autoFocus
          autoComplete="off"
          className={field + " text-base font-normal focus:border-accent"}
          disabled={saving}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder="输入你熟悉的名字"
          maxLength={50}
        />
      </label>
      <p className="mt-2 flex items-center gap-1.5 text-sm text-secondary">
        <Icon icon="lucide:lock-keyhole" size={14} />
        仅当前网站账号可见，原昵称会保留在括号中。
      </p>
      {error && <p role="alert" className="mt-3 text-sm">{error}</p>}
      <div className="mt-5 flex items-center justify-end gap-3">
        {initial && (
          <button
            type="button"
            className={textButton + " mr-auto"}
            disabled={saving}
            onClick={() => setDraft("")}
          >
            清空备注
          </button>
        )}
        <button type="button" className={button} onClick={close}>取消</button>
        <button
          className={primary + " disabled:opacity-50"}
          disabled={saving || draft.trim() === initial}
        >
          {saving ? "保存中…" : initial && !draft.trim() ? "移除备注" : "保存"}
        </button>
      </div>
    </form>
  );
}

function ProfileHistory({ author }) {
  const [page, setPage] = useState({ before: null });
  const [versions, setVersions] = useState([]);
  const [result, setResult] = useState(null);
  useEffect(() => {
    const request = new AbortController();
    const suffix = page.before ? "?before=" + page.before : "";
    api("/accounts/" + encodeURIComponent(author.id) + "/history" + suffix, {
      signal: request.signal,
    }).then(
      (data) => {
        if (request.signal.aborted) return;
        setVersions((previous) => [...previous, ...data.versions]);
        setResult({ page, next: data.next });
      },
      (e) => {
        if (!request.signal.aborted) setResult({ page, error: e.message });
      },
    );
    return () => request.abort();
  }, [author.id, page]);
  const loading = result?.page !== page;
  return (
    <>
      <p className="mb-5 text-sm text-secondary">
        {author.handle && <strong>@{author.handle} · </strong>}
        时间为本站首次观察到该版本的时间。
      </p>
      <ol>
        {versions.map((entry, index) => {
          const older = versions[index + 1];
          const changes = older && [
            entry.name !== older.name && "昵称",
            entry.bio !== older.bio && "简介",
          ].filter(Boolean).join("、");
          return (
            <li key={entry.version} className="relative ml-1 border-l border-line pb-6 pl-5 last:border-transparent">
              <span
                className={
                  "absolute top-1.5 -left-[5px] size-[9px] rounded-full ring-4 ring-canvas " +
                  (index === 0 ? "bg-accent" : "bg-outline")
                }
              />
              <p className="flex flex-wrap items-center gap-x-2 text-[13px] leading-5 text-secondary">
                <time dateTime={entry.observedAt}>{dateLabel(entry.observedAt, true)}</time>
                {index === 0 && <b className="text-link">当前版本</b>}
                {changes && <span>{changes}已更新</span>}
              </p>
              <p dir="auto" className="mt-1 font-extrabold wrap-anywhere">
                {entry.name ?? "昵称未记录"}
              </p>
              {entry.bio ? (
                <p dir="auto" className="mt-1 whitespace-pre-wrap wrap-anywhere">{entry.bio}</p>
              ) : (
                <p className="mt-1 text-secondary">{entry.bio === "" ? "简介为空" : "简介未记录"}</p>
              )}
            </li>
          );
        })}
      </ol>
      {loading ? (
        <p role="status" className="py-3 text-center text-secondary">正在读取资料历史…</p>
      ) : result.error ? (
        <p role="alert" className="text-sm">
          {result.error}{" "}
          <button className={textButton} onClick={() => setPage({ ...page })}>重试</button>
        </p>
      ) : result.next ? (
        <button
          type="button"
          className={button + " w-full"}
          onClick={() => setPage({ before: result.next })}
        >
          查看更早的版本
        </button>
      ) : versions.length < 2 ? (
        <p className="text-sm text-secondary">暂无更早的昵称或简介记录。</p>
      ) : null}
    </>
  );
}

export function AnnotationPanel({ panel, author, close }) {
  const closing = useRef(false);
  function dismiss() {
    if (!closing.current) {
      closing.current = true;
      close();
    }
  }
  return (
    <ArchiveDialog name={panel === "alias" ? "作者备注" : "资料历史"} close={dismiss}>
      {panel === "alias" ? (
        <AliasEditor author={author} close={dismiss} />
      ) : (
        <ProfileHistory author={author} />
      )}
    </ArchiveDialog>
  );
}
