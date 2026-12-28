"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { downloadZip, labels, working } from "./AuthorExport";
import { api, dateLabel, mutate, queryPath, useResource } from "./client";
import { usePanelTabs, useViewState } from "./useViewMemory";
import Icon from "./Icon";
import { AuthorName, Avatar, Empty, ErrorBox, Loading } from "./Shared";
import {
  button,
  dialogStyle,
  iconButton,
  muted,
  primary,
  textButton,
} from "./styles";

const tabs = [
  ["all", "全部", "还没有离线包"],
  ["active", "进行中", "当前没有生成任务"],
  ["history", "历史记录", "还没有历史记录"],
];

function AuthorPicker({ close, submit, busy, error }) {
  const ref = useRef(null);
  const [term, setTerm] = useState("");
  const [revision, reload] = useState(0);
  const accounts = useResource("/accounts", revision);
  useEffect(() => {
    const dialog = ref.current;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  const query = term.trim().replace(/^@/, "").toLowerCase();
  const matches = accounts.data?.accounts.filter(
    (a) =>
      a.id &&
      a.count !== 0 &&
      [a.handle, a.name].some((s) => s?.toLowerCase().includes(query)),
  );
  return (
    <dialog
      ref={ref}
      aria-label="新建离线包"
      className={dialogStyle + " flex-col open:flex"}
      onCancel={(e) => {
        e.preventDefault();
        close();
      }}
      onClick={(e) => {
        if (e.target !== ref.current) return;
        const b = e.target.getBoundingClientRect();
        if (
          e.clientX < b.left ||
          e.clientX > b.right ||
          e.clientY < b.top ||
          e.clientY > b.bottom
        )
          close();
      }}
    >
      <div className="mb-3 flex items-center gap-3">
        <button
          type="button"
          aria-label="关闭"
          className={iconButton}
          onClick={close}
        >
          <Icon icon="lucide:x" />
        </button>
        <h2 className="text-xl font-bold">新建离线包</h2>
      </div>
      <p className={muted}>
        选择一位作者，打包已归档的帖子和媒体。仍在下载的附件不会包含在这次生成的
        ZIP 中。
      </p>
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
      {error && <ErrorBox text={error} />}
      <div className="-mx-2 min-h-0 overflow-y-auto overscroll-contain">
        {accounts.error ? (
          <ErrorBox text={accounts.error} retry={() => reload((n) => n + 1)} />
        ) : !matches ? (
          <Loading />
        ) : !matches.length ? (
          <p className="p-4 text-secondary">没有匹配且已有帖子的作者</p>
        ) : (
          matches.map((a) => (
            <button
              key={a.id}
              className="flex w-full items-center gap-3 rounded-xl p-2 text-left hover:bg-hover focus-visible:-outline-offset-2"
              disabled={busy}
              onClick={() => submit(a.id)}
            >
              <Avatar author={a} />
              <span className="min-w-0 flex-1">
                <b className="block truncate">
                  <AuthorName author={a} />
                </b>
                <span className="block truncate text-secondary">
                  {a.handle && "@" + a.handle}
                  {a.count != null && " · " + a.count + " 条"}
                </span>
              </span>
              <span className={textButton}>生成</span>
            </button>
          ))
        )}
      </div>
    </dialog>
  );
}

function fileSize(n) {
  const unit = n >= 1073741824 ? 3 : n >= 1048576 ? 2 : n >= 1024 ? 1 : 0;
  return (
    (n / 1024 ** unit).toLocaleString("zh-CN", { maximumFractionDigits: 1 }) +
    " " +
    ["B", "KB", "MB", "GB"][unit]
  );
}

function Package({ job, submit, busy, update }) {
  const [error, setError] = useState("");
  const [checking, setChecking] = useState(false);
  const available = job.state === "succeeded";
  async function download() {
    if (checking) return;
    setChecking(true);
    setError("");
    try {
      await downloadZip(job.id, update);
    } catch (e) {
      setError(e.message);
    } finally {
      setChecking(false);
    }
  }
  return (
    <article className="flex gap-3 border-b border-line px-4 py-3 transition-colors duration-200 hover:bg-hover">
      <Link
        className="h-fit shrink-0 rounded-full hover:brightness-90"
        aria-label={"查看" + job.author.name + "的主页"}
        href={"/authors/" + encodeURIComponent(job.accountId)}
      >
        <Avatar author={job.author} />
      </Link>
      <div className="min-w-0 flex-1">
        <Link
          href={"/authors/" + encodeURIComponent(job.accountId)}
          className="flex min-w-0 gap-1 leading-5"
        >
          <b className="truncate hover:underline">
            <AuthorName author={job.author} />
          </b>
          {job.author.handle && (
            <span className="truncate text-secondary">
              @{job.author.handle}
            </span>
          )}
        </Link>
        <time className={muted} dateTime={job.createdAt}>
          {dateLabel(job.createdAt, true)}
        </time>
        <div className="mt-2 flex flex-wrap items-center gap-2" role="status">
          <Icon
            icon={
              available
                ? "lucide:package-check"
                : job.state === "running"
                  ? "lucide:loader-circle"
                  : job.state === "queued"
                    ? "lucide:clock"
                    : "lucide:package-x"
            }
            className={
              available
                ? "text-emerald-600"
                : working(job)
                  ? "text-accent " +
                    (job.state === "running" ? "motion-safe:animate-spin" : "")
                  : "text-secondary"
            }
            size={18}
          />
          <span className="font-bold">{labels[job.state]}</span>
          {available && (
            <span className={muted}>
              {job.events} 条记录 · {fileSize(job.bytes)}
            </span>
          )}
        </div>
        {available && (
          <p className={muted + " mt-1"}>
            有效至 {dateLabel(job.expiresAt, true)}
          </p>
        )}
        {available && job.missingAttachments > 0 && (
          <p className={muted + " mt-1"}>
            {job.missingAttachments} 个附件尚未归档，待下载完成后可重新生成。
          </p>
        )}
        {!working(job) && (
          <div className="mt-3 flex flex-wrap gap-2">
            {available && (
              <button
                className={primary}
                onClick={download}
                disabled={checking}
              >
                <Icon icon="lucide:download" size={16} />
                {checking ? "检查中…" : "下载 ZIP"}
              </button>
            )}
            <button
              className={button}
              disabled={busy || checking}
              onClick={() => submit(job.accountId)}
            >
              {job.state === "failed" ? "重试" : "重新生成"}
            </button>
          </div>
        )}
        {error && <ErrorBox text={error} />}
      </div>
    </article>
  );
}

const isExportGroup = (value) => tabs.some(([key]) => key === value);
const firstPage = [];

export default function Exports() {
  const [group, setGroup, ready] = useViewState(
    "exports",
    "all",
    isExportGroup,
  );
  const [pages, setPages] = useViewState("export-pages", firstPage);
  const [picker, setPicker] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [loadError, setLoadError] = useState("");
  const [result, setResult] = useViewState("export-list", null);
  const [revision, reload] = useState(0);
  const path = queryPath("/exports", { group, cursor: pages.at(-1) });
  const data = result?.path === path ? result.data : null;
  useEffect(() => {
    if (!ready) return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer,
      loading = false;
    async function fetchList() {
      if (signal.aborted || loading) return;
      clearTimeout(timer);
      loading = true;
      try {
        const data = await api(path, { signal });
        if (signal.aborted) return;
        setResult({ path, data });
        setLoadError("");
        timer = setTimeout(
          fetchList,
          data.exports.some(working) || group === "active" ? 2500 : 30000,
        );
      } catch (e) {
        if (!signal.aborted) {
          setLoadError(e.message);
          timer = setTimeout(fetchList, 10000);
        }
      } finally {
        loading = false;
      }
    }
    function visibility() {
      if (document.hidden) clearTimeout(timer);
      else fetchList();
    }
    fetchList();
    document.addEventListener("visibilitychange", visibility);
    return () => {
      controller.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [path, revision, group, ready]);
  const reset = usePanelTabs(group, (next) => {
    setGroup(next);
    setPages([]);
    setError("");
    setLoadError("");
    reload((n) => n + 1);
  });
  async function submit(id) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await mutate(
        "/accounts/" + encodeURIComponent(id) + "/exports",
        "POST",
        {},
      );
      setPicker(false);
      reset("all");
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }
  function update(latest) {
    setResult(
      (old) =>
        old && {
          ...old,
          data: {
            ...old.data,
            exports: old.data.exports.map((j) =>
              j.id === latest.id ? { ...j, ...latest } : j,
            ),
          },
        },
    );
  }
  return (
    <>
      <div className="flex flex-wrap items-center gap-3 px-4 py-3">
        <p className="min-w-36 flex-1 text-sm leading-5 text-balance text-secondary">
          离线包独立生成。下载并解压后，打开{" "}
          <span className="whitespace-nowrap">index.html</span> 阅读。
        </p>
        <button
          className={primary}
          disabled={busy}
          onClick={() => {
            setError("");
            setPicker(true);
          }}
        >
          <Icon icon="lucide:plus" size={17} />
          新建离线包
        </button>
      </div>
      <nav
        aria-label="离线包分类"
        className="sticky top-[53px] z-20 flex border-b border-line bg-canvas/95 backdrop-blur-md"
      >
        {tabs.map(([key, label]) => (
          <button
            key={key}
            className="flex h-[53px] flex-1 justify-center font-medium text-secondary hover:bg-hover aria-current:font-bold aria-current:text-content"
            aria-current={group === key ? "page" : undefined}
            onClick={() => {
              window.scrollTo(0, 0);
              reset(key);
            }}
          >
            <span className="relative flex items-center">
              {label}
              {group === key && (
                <span className="tab-line absolute inset-x-0 bottom-0 h-1 rounded-full bg-accent" />
              )}
            </span>
          </button>
        ))}
        <button
          className={iconButton + " mx-2 self-center"}
          aria-label="刷新离线包"
          onClick={() => reload((n) => n + 1)}
        >
          <Icon icon="lucide:refresh-cw" size={18} />
        </button>
      </nav>
      {loadError && (
        <ErrorBox text={loadError} retry={() => reload((n) => n + 1)} />
      )}
      {!picker && error && <ErrorBox text={error} />}
      {!data ? (
        !loadError && <Loading />
      ) : !data.exports.length ? (
        <Empty
          title={tabs.find((t) => t[0] === group)[2]}
          info={
            group === "active"
              ? "生成完成的离线包可以在历史记录中找到。"
              : "点击「新建离线包」，选择要保存的归档作者。"
          }
        />
      ) : (
        data.exports.map((job) => (
          <Package key={job.id} {...{ job, submit, busy, update }} />
        ))
      )}
      {(pages.length > 0 || data?.nextCursor) && (
        <div className="flex justify-between p-4">
          <button
            className={textButton}
            disabled={!pages.length}
            onClick={() => {
              setPages((old) => old.slice(0, -1));
              window.scrollTo(0, 0);
            }}
          >
            上一页
          </button>
          <button
            className={textButton}
            disabled={!data?.nextCursor}
            onClick={() => {
              setPages((old) => [...old, data.nextCursor]);
              window.scrollTo(0, 0);
            }}
          >
            下一页
          </button>
        </div>
      )}
      {picker && (
        <AuthorPicker
          close={() => {
            setPicker(false);
            setError("");
          }}
          {...{ busy, error, submit }}
        />
      )}
    </>
  );
}
