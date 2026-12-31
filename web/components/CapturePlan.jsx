"use client";
import { useEffect, useRef, useState } from "react";
import { AuthorIdentity } from "./Shared";
import { api, mutate } from "./client";
import { ArchiveDialog } from "./ArchiveDialog";
import { CaptureOnce } from "./CaptureOnce";
import Icon from "./Icon";
import { button, primary, textButton } from "./styles";

const fields = {
  original: "原创",
  reply: "回复",
  repost: "转帖",
  article: "文章",
  comments: "评论",
};

const contentFields = Object.keys(fields).filter((key) => key !== "comments");

function SyncFrequency({ scheduled, disabled, onChange }) {
  return (
    <div
      role="group"
      aria-label="同步频率"
      className="col-span-full flex min-w-0 flex-wrap items-center justify-between gap-x-2 gap-y-1 py-1.5"
    >
      <span className="text-[13px] font-medium text-secondary">
        {scheduled === null ? "频率不一" : "同步频率"}
      </span>
      <div className="inline-flex max-w-full items-center gap-0.5 rounded-full bg-surface p-0.5 ring-1 ring-line">
        {[true, false].map((value) => (
          <button
            key={String(value)}
            type="button"
            className="min-h-9 rounded-full px-3 text-[13px] font-medium text-secondary hover:bg-content/5 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:opacity-45 aria-pressed:bg-content aria-pressed:font-bold aria-pressed:text-canvas aria-pressed:hover:bg-content transition-transform pointer-coarse:min-h-10"
            aria-pressed={scheduled === value}
            disabled={disabled}
            onClick={() => onChange(value)}
          >
            {value ? "定时同步" : "仅同步这一次"}
          </button>
        ))}
      </div>
    </div>
  );
}

function entry(line, i) {
  let handle = line.trim().replace(/^@/, "");
  let post;
  if (!/^\w{1,15}$/.test(handle)) {
    try {
      const url = new URL(/^https:\/\//i.test(line) ? line : "https://" + line);
      const match = url.pathname.match(
        /^\/(@?\w{1,15}|i\/web)(?:\/(?:status(?:es)?\/([1-9]\d{0,31})(?:\/(?:photo|video)\/[1-4])?|with_replies|reposts|media|articles|highlights|photo|header_photo))?\/?$/,
      );
      if (
        !match ||
        !/^(?:(?:www|mobile)\.)?(?:x|twitter)\.com$/.test(url.host) ||
        url.username ||
        url.password ||
        /[\s\\]/.test(line)
      )
        throw new Error();
      handle = match[1].replace(/^@/, "");
      post = match[2];
    } catch {
      throw Error(
        "第 " + (i + 1) + " 行格式有误，请检查链接或用户名。整批尚未提交。",
      );
    }
  }
  return {
    line,
    handle,
    post,
    key: post ? "post:" + post : "@" + handle.toLowerCase(),
  };
}

export function planFor(text) {
  const lines = text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  if (lines.length > 50) throw Error("每批最多 50 项。");
  return lines.map(entry);
}

// A handle in a shared URL is a preview hint only. Every status ID and
// per-row choice still goes to the server for independent verification.
function previewGroups(rows) {
  const groups = new Map();
  for (const row of new Map(rows.map((r) => [r.key, r])).values()) {
    const handle = row.handle.toLowerCase();
    const key = row.post && ["i", "i/web"].includes(handle) ? row.key : "@" + handle;
    if (!groups.has(key)) groups.set(key, []);
    const group = groups.get(key);
    // Prefer a direct account request, even when the account was entered last.
    if (row.post) group.push(row);
    else group.unshift(row);
  }
  return [...groups.values()];
}

async function previewGroup(group, signal) {
  const results = {};
  const expected = group[0].handle.toLowerCase();
  let shared = null;
  for (const [index, row] of group.entries()) {
    if (signal.aborted || shared) break;
    if (results[row.key]) continue;
    try {
      const related = !index && group.length > 1
        ? group.slice(1).map((other) => other.post)
        : undefined;
      const { author, known } = await api("/crawl/preview", {
        method: "POST",
        body: JSON.stringify({ text: row.line.split(/[?#]/)[0], related }),
        signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]),
      });
      for (const [id, saved] of Object.entries(known ?? {}))
        results["post:" + id] = saved;
      if (author) results[row.key] = author;
      shared = Object.values(results).find((a) => a?.handle?.toLowerCase() === expected);
    } catch {
      // Another link from this author may be accessible.
    }
  }
  return Object.fromEntries(group.map((row) => [row.key, results[row.key] ?? shared ?? null]));
}

export function CapturePlan({ rows, busy, onConfirm, cancel }) {
  const [authors, setAuthors] = useState({});
  const [options, setOptions] = useState({});
  const [error, setError] = useState("");
  const firstInvalid = useRef(null);
  const unique = [...new Map(rows.map((r) => [r.key, r])).values()];
  const hasAccounts = unique.some((row) => !row.post);
  useEffect(() => {
    const controller = new AbortController();
    const pending = previewGroups(rows);
    async function fetchNext() {
      while (pending.length && !controller.signal.aborted) {
        const group = pending.shift();
        const matches = await previewGroup(group, controller.signal);
        if (!controller.signal.aborted)
          setAuthors((prev) => ({ ...prev, ...matches }));
      }
    }
    // A component remount should not spend the two available preview slots.
    queueMicrotask(() => {
      fetchNext();
      fetchNext();
    });
    return () => controller.abort();
  }, [rows]);

  function enabled(row, field) {
    return options[row.key]?.[field] !== false;
  }
  function change(list, field, checked) {
    setError("");
    setOptions((prev) => {
      const next = { ...prev };
      for (const row of list)
        next[row.key] = { ...prev[row.key], [field]: checked };
      return next;
    });
  }
  const selected = unique.filter((row) => enabled(row, "selected"));
  const accounts = selected.filter((row) => !row.post);
  const custom = selected.some((row) =>
    !enabled(row, "scheduled") || Object.keys(fields).some((key) => !enabled(row, key)),
  );
  function frequency(row) {
    const list = row ? [row] : accounts;
    const timed = list.filter((item) => enabled(item, "scheduled")).length;
    return (
      <SyncFrequency
        scheduled={timed && timed < list.length ? null : timed === list.length}
        disabled={busy || !list.length || (row && !enabled(row, "selected"))}
        onChange={(value) => change(list, "scheduled", value)}
      />
    );
  }
  const invalid = selected.find(
    (row) =>
      !row.post &&
      !contentFields.some((key) => enabled(row, key)),
  );
  function resetSelected() {
    setError("");
    setOptions((prev) => {
      const next = { ...prev };
      for (const row of selected) delete next[row.key];
      return next;
    });
  }

  function toggle(list, field, label, row) {
    const selection = field === "selected";
    const checked = list.length > 0 && list.every((row) => enabled(row, field));
    const mixed = !checked && list.some((row) => enabled(row, field));
    const disabled =
      busy ||
      !list.length ||
      (!!row && !selection && !enabled(row, "selected"));
    const showHeading = !selection && (!row || unique.length === 1);
    return (
      <label
        key={field}
        title={mixed ? "部分已选" : label}
        className={
          "relative flex min-h-11 items-center gap-1.5 rounded-lg text-sm has-disabled:opacity-45 has-focus-visible:outline-2 has-focus-visible:outline-accent " +
          (selection
            ? "min-w-11 justify-end"
            : "justify-center hover:bg-accent/5") +
          (showHeading ? " flex-col py-2" : !selection ? " @max-[509px]:flex-col @max-[509px]:py-2" : "") +
          (field === "comments" && hasAccounts ? " col-start-5" : "")
        }
      >
        <input
          type="checkbox"
          aria-label={label}
          disabled={disabled}
          className="absolute inset-0 size-full cursor-pointer opacity-0 disabled:cursor-default"
          checked={checked}
          ref={(input) => {
            if (input) input.indeterminate = mixed;
            if (row && row === invalid && field === "original")
              firstInvalid.current = input;
          }}
          onChange={() => change(list, field, !checked)}
        />
        {selection ? (
          <>
            {!row && <span className="font-medium">{label}</span>}
            <span
              className={
                "grid size-5 place-items-center rounded-full " +
                (checked || mixed
                  ? "bg-accent text-white"
                  : "border-2 border-secondary")
              }
            >
              {(checked || mixed) && (
                <Icon
                  icon={mixed ? "lucide:minus" : "lucide:check"}
                  size={15}
                  strokeWidth={3}
                />
              )}
            </span>
          </>
        ) : (
          <>
            <span className={showHeading ? "" : "@min-[510px]:hidden"}>
              {label}
            </span>
            <span
              className={
                "pointer-events-none flex h-4 w-7 shrink-0 items-center rounded-full p-0.5 @min-[510px]:h-5 @min-[510px]:w-8 " +
                (checked ? "bg-accent" : "bg-secondary")
              }
            >
              {mixed ? (
                <span className="mx-auto h-0.5 w-3 rounded-full bg-white" />
              ) : (
                <span
                  className={
                    "size-3 rounded-full bg-white motion-safe:transition-transform @min-[510px]:size-4 " +
                    (checked ? "translate-x-3" : "")
                  }
                />
              )}
            </span>
          </>
        )}
      </label>
    );
  }

  function controls(row) {
    const list = row ? [row] : selected;
    const accounts = list.filter((item) => !item.post);
    return (
      <div
        className={
          "col-span-full grid @min-[510px]:col-start-2 @min-[510px]:col-end-3 @min-[510px]:row-start-1 " +
          (hasAccounts ? "grid-cols-5" : "justify-end")
        }
      >
        {Object.entries(fields).map(([key, label]) => {
          if (key !== "comments" && (row?.post || !hasAccounts)) return null;
          return toggle(key === "comments" ? list : accounts, key, label, row);
        })}
      </div>
    );
  }
  function confirm() {
    if (invalid) {
      setError(
        "请为 " + invalid.key + " 至少选择一种帖子类型，或取消勾选该账号。",
      );
      firstInvalid.current?.focus();
      return;
    }
    const chosen = rows.filter((r) => enabled(r, "selected"));
    const strategies = chosen.map((row) =>
      Object.fromEntries(
        [...Object.keys(fields), ...(row.post ? [] : ["scheduled"])]
          .filter((key) => !enabled(row, key) || (key === "article" && !row.post && !enabled(row, "original")))
          .map((key) => [key, enabled(row, key)]),
      ),
    );

    const payload = { text: chosen.map((row) => row.line).join("\n") };
    if (strategies.some((p) => Object.keys(p).length))
      payload.strategies = strategies;
    onConfirm(payload);
  }
  const rowLayout =
    "grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-2 " +
    (hasAccounts
      ? "@min-[510px]:grid-cols-[minmax(0,1fr)_17.5rem_2.75rem]"
      : "@min-[510px]:grid-cols-[minmax(0,1fr)_5rem_2.75rem]");
  return (
    <section aria-label="抓取选项" className="@container min-w-0 flex-1 pb-2">
      <div className="flex items-center justify-between">
        <h3 className="text-xl font-bold">抓取选项</h3>
        <div className="flex items-center gap-3">
          <span
            className="text-[13px] tabular-nums text-secondary"
            aria-live="polite"
          >
            已选 {selected.length}/{unique.length}
          </span>
          {toggle(unique, "selected", "全选")}
        </div>
      </div>
      <p className="mb-3 text-[13px] leading-5 text-secondary">
        回复是作者回复别人的帖子，评论是帖子下的讨论。已有归档直接关联，保留原同步设置。
      </p>
      {unique.length > 1 && (
        <div
          role="group"
          aria-label="批量设置"
          className={rowLayout + " border-t border-line"}
        >
          <div className="col-span-full flex items-center justify-between gap-4 @min-[510px]:col-span-1 @min-[510px]:justify-start">
            <b className="text-[15px]">批量设置</b>
            <button
              type="button"
              className={textButton + " min-h-10"}
              onClick={resetSelected}
              disabled={!custom || busy}
            >
              恢复默认
            </button>
          </div>
          {controls(null)}
          {unique.filter((item) => !item.post).length > 1 && frequency()}
        </div>
      )}
      <div className="max-h-[clamp(10rem,calc(100dvh-28rem),42dvh)] divide-y divide-line overflow-y-auto overscroll-contain border-y border-line">
        {unique.map((row) => {
          const author = authors[row.key];
          return (
            <div
              key={row.key}
              className={rowLayout + " pt-3 pb-1 @min-[510px]:py-3"}
              role="group"
              aria-label={row.key}
            >
              <AuthorIdentity
                author={author}
                href={author?.id ? "/authors/" + author.id : null}
                handle={row.post ? null : row.handle}
                fallback={row.post ? "帖子 " + row.post : row.key}
              >
                <span className="block truncate text-[13px] text-secondary">
                  {author === undefined
                    ? "正在获取资料…"
                    : !author
                      ? "暂无资料，可直接提交"
                      : row.post
                        ? "帖子 " + row.post
                        : null}
                </span>
              </AuthorIdentity>
              {toggle([row], "selected", "选择 " + row.key, row)}
              {controls(row)}
              {!row.post && frequency(row)}
            </div>
          );
        })}
      </div>
      {error && (
        <p role="alert" className="pt-2 text-sm text-danger">
          {error}
        </p>
      )}
      <div className="flex items-center justify-between pt-3">
        <button
          type="button"
          className={button}
          onClick={cancel}
          disabled={busy}
        >
          返回编辑
        </button>
        <button
          type="button"
          className={primary}
          disabled={busy || !selected.length}
          onClick={confirm}
        >
          {busy ? "提交中…" : "确认加入队列"}
        </button>
      </div>
    </section>
  );
}

const hints = {
  original: "作者发布的帖子及其中的媒体",
  reply: "作者对其他帖子发表的回复",
  repost: "作者转发的帖子，复用已归档的原帖",
  article: "作者发布的长篇文章，关闭后也会跳过时间线中的文章",
  comments: "自动获取作者帖子下的公开讨论",
};

export function CaptureSettings({
  target,
  author,
  refresh,
  notify,
  compact = false,
  profile = false,
  join = false,
}) {
  const [draft, setDraft] = useState(null);
  const [once, setOnce] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const handle = target?.handle || author?.handle;
  if (!handle) return null;
  const title = "抓取设置 @" + handle;
  async function save() {
    if (busy) return;
    if (contentFields.every((key) => draft[key] === false))
      return setError(
        "请至少选择一种帖子类型。要停止全部抓取，请使用暂停同步。",
      );
    setBusy(true);
    try {
      let result;
      if (target)
        await mutate(
          "/targets/" + encodeURIComponent(handle) + "/policy",
          "POST",
          { strategy: draft },
        );
      else
        result = await mutate("/crawl", "POST", {
          text: "@" + handle,
          ...(Object.keys(draft).length ? { strategies: [draft] } : {}),
        });
      setDraft(null);
      refresh?.();
      window.dispatchEvent(new Event("archive-updated"));
      notify?.(
        target
          ? "已保存 @" + handle + " 的抓取设置"
          : result?.linked || result?.duplicates
            ? "@" + handle + " 已关联归档，沿用原同步设置"
            : draft.scheduled === false
              ? "@" + handle + " 已加入队列，仅同步这一次"
              : "已提交 @" + handle + " 的同步请求",
      );
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <button
        type="button"
        aria-label={join ? "加入同步 @" + handle : title}
        title={join ? "选择同步频率和抓取内容" : title}
        aria-haspopup="dialog"
        className={
          join
            ? primary + " shrink-0 whitespace-nowrap text-sm"
            : profile
              ? button + " max-[419px]:gap-1.5 max-[419px]:px-3"
            : compact
              ? textButton
              : "inline-flex min-h-9 items-center gap-1.5 rounded-full px-1 text-sm font-medium text-link hover:underline"
        }
        onClick={() => {
          setOnce(false);
          const prior = target?.capturePolicy || {};
          setDraft(prior.original === false && prior.article == null ? { ...prior, article: false } : prior);
          setError("");
        }}
      >
        {join ? "加入同步" : <><Icon icon="lucide:sliders-horizontal" size={16} />抓取设置</>}
      </button>
      {draft && (
        <ArchiveDialog name={title} close={() => setDraft(null)}>
          <AuthorIdentity author={author || target?.author} handle={handle} />
          <div className="-mx-5 mt-2 flex border-b border-line">
            {["同步设置", "单次抓取"].map((label, index) => (
              <button
                key={label}
                type="button"
                disabled={busy}
                aria-pressed={once === Boolean(index)}
                className="group flex h-12 flex-1 justify-center text-[15px] font-medium text-secondary hover:bg-surface aria-pressed:font-bold aria-pressed:text-content"
                onClick={() => setOnce(Boolean(index))}
              >
                <span className="relative flex items-center after:absolute after:inset-x-0 after:bottom-0 after:h-1 after:rounded-full group-aria-pressed:after:bg-accent">
                  {label}
                </span>
              </button>
            ))}
          </div>
          {once ? (
            <CaptureOnce
              key={handle}
              handle={handle}
              author={author || target?.author}
              busy={busy}
              setBusy={setBusy}
              done={refresh}
              close={() => setDraft(null)}
            />
          ) : (
            <>
              <div className="mt-2">
                <SyncFrequency
                  scheduled={draft.scheduled !== false}
                  disabled={busy}
                  onChange={(scheduled) => setDraft({ ...draft, scheduled })}
                />
              </div>
              <p className="mt-2 mb-1 text-[13px] text-secondary">
                {draft.scheduled === false && (
                  <span className="mb-1 block text-content">
                    {target ? "保留已有归档，本轮结束后不再定时更新。" : "完成本轮归档后不再自动更新。"}
                  </span>
                )}
                {target ? (
                  <>
                    只改频率不会中断抓取。修改内容范围后，正在运行的任务会按新范围从断点自动重启。
                    已发出的请求可能完成，已归档内容会保留。
                    <span className="mt-1 block">
                      私密任务仍限于本轮授权。若未授权转帖，需在个人会话中开启「包含转推」。
                    </span>
                  </>
                ) : (
                  <>
                    确认后按所选频率和内容加入队列。已归档的账号沿用原设置。
                    {author?.protected &&
                      "私密内容仍需单独授权，转帖还需在私密任务中开启。"}
                  </>
                )}
              </p>
              {Object.entries(fields).map(([key, label]) => {
                const enabled = draft[key] !== false;
                return (
                  <button
                    key={key}
                    type="button"
                    role="switch"
                    aria-label={label}
                    aria-checked={enabled}
                    disabled={busy}
                    className="flex min-h-16 w-full items-center justify-between gap-4 py-3 text-left"
                    onClick={() => {
                      setError("");
                      setDraft({
                        ...draft,
                        ...(key === "original" && enabled && draft.article == null ? { article: true } : {}),
                        [key]: !enabled,
                      });
                    }}
                  >
                    <span>
                      <b>{label}</b>
                      <span className="mt-1 block text-[13px] text-secondary">
                        {hints[key]}
                      </span>
                    </span>
                    <span
                      className={
                        "flex h-5 w-[34px] shrink-0 items-center rounded-full p-0.5 " +
                        (enabled ? "bg-accent" : "bg-secondary")
                      }
                    >
                      <span
                        className={
                          "size-4 rounded-full bg-white motion-safe:transition-transform " +
                          (enabled ? "translate-x-[14px]" : "")
                        }
                      />
                    </span>
                  </button>
                );
              })}
              {error && (
                <p className="py-2 text-danger" role="alert">
                  {error}
                </p>
              )}
              <div className="sticky -bottom-5 -mx-5 -mb-5 mt-2 flex items-center justify-end gap-5 border-t border-line bg-canvas px-5 pt-3 pb-[max(16px,env(safe-area-inset-bottom))]">
                <button
                  type="button"
                  className={textButton}
                  onClick={() => setDraft(null)}
                >
                  取消
                </button>
                <button
                  type="button"
                  className={primary}
                  disabled={busy}
                  onClick={save}
                >
                  {busy ? "保存中…" : target ? "保存" : draft.scheduled === false ? "开始本次同步" : "加入同步"}
                </button>
              </div>
            </>
          )}
        </ArchiveDialog>
      )}
    </>
  );
}
