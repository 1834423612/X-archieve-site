"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import ExportPicker from "./ExportPicker";
import ExportUsage from "./ExportUsage";
import { useSession } from "./SessionGate";
import { downloadZip, failureReason, labels, working } from "./AuthorExport";
import { api, dateLabel, queryPath } from "./client";
import { usePanelTabs, useViewState } from "./useViewMemory";
import Icon from "./Icon";
import { AuthorName, Avatar, Empty, ErrorBox, Loading } from "./Shared";
import {
  button,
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


function fileSize(n) {
  const unit = n >= 1073741824 ? 3 : n >= 1048576 ? 2 : n >= 1024 ? 1 : 0;
  return (
    (n / 1024 ** unit).toLocaleString("zh-CN", { maximumFractionDigits: 1 }) +
    " " +
    ["B", "KB", "MB", "GB"][unit]
  );
}

function Package({ job, choose, update }) {
  const { admin } = useSession();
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
            {job.missingAttachments} 个附件尚未归档。
          </p>
        )}
        {job.state === "failed" && (
          <p className={muted + " mt-1 leading-5"}>{failureReason(job)}</p>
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
            {(!available || admin) && (
              <button
                className={button}
                disabled={checking}
                onClick={() => choose({ author: job.author, regenerate: available && admin })}
              >
                {job.state === "failed" ? "重试" : "重新生成"}
              </button>
            )}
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
  const [notice, setNotice] = useState("");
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
      if (signal.aborted || loading || document.hidden) return;
      clearTimeout(timer);
      loading = true;
      try {
        const data = await api(path, { signal });
        if (signal.aborted) return;
        setResult({ path, data });
        setLoadError("");
        timer = setTimeout(
          fetchList,
          data.exports.some(working) ? 2500 : 30000,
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
    setLoadError("");
    reload((n) => n + 1);
  });
  function submitted({ exports: packages, reused = 0 }) {
    setPicker(false);
    reset(group === "history" && reused < packages.length ? "active" : group);
    setNotice("已提交 " + packages.length + " 位作者" + (reused ? "，已复用 " + reused + " 个离线包" : "") + "。");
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
          onClick={() => setPicker({})}
        >
          <Icon icon="lucide:plus" size={17} />
          新建离线包
        </button>
      </div>
      {data?.cloudUsage && <ExportUsage />}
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
              setNotice("");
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
      {notice && <p role="status" className="px-4 pt-3 text-sm text-secondary">{notice}</p>}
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
          <Package key={job.id} job={job} choose={setPicker} update={update} />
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
        <ExportPicker {...picker} close={() => setPicker(false)} onSubmitted={submitted} />
      )}
    </>
  );
}
