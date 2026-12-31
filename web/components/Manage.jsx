"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import Icon from "./Icon";
import { providerName } from "./CrawlRows";
import Organize from "./Organize";
import AuthorCleanup from "./AuthorCleanup";
import StorageUsage from "./StorageUsage";
import MediaProgress from "./MediaProgress";
import { resumeMedia } from "./useMediaAvailability";
import { button, field, muted, panel, primary, textButton } from "./styles";
import { dateLabel, mutate } from "./client";
import { CapturePlan, CaptureSettings, planFor } from "./CapturePlan";
import { AuthorIdentity, ErrorBox, Loading } from "./Shared";

const records =
  panel +
  " border-t divide-y divide-line [&>li]:flex [&>li]:items-center [&>li]:gap-2.5 [&>li]:px-4 [&>li]:py-3 [&_li>div]:min-w-0 [&_li>div]:flex-1 [&_b]:text-sm [&_small]:block [&_small]:text-xs [&_small]:wrap-anywhere [&_small]:text-secondary";
const methods = [
  { id: "json", name: "导入文件", icon: "lucide:file-json" },
  { id: "collection", name: "官方收藏文件", icon: "lucide:bookmark" },
  { id: "url", name: "帖子链接", icon: "lucide:link-2" },
  { id: "handle", name: "账号来源", icon: "lucide:at-sign" },
  { id: "window", name: "历史时间段", icon: "lucide:calendar-range" },
];
const stateNames = {
  ready: "排队中",
  leased: "进行中",
  dead_letter: "重试已用尽",
  edge_too_large: "文件超过抓取上限，请核对本站和媒体 Worker 的大小设置",
  endpoint_exhausted: "已读至来源末尾",
  page_budget: "已达本轮页数上限",
  repeated_cursor: "来源重复返回游标",
  recent_scan: "已衔接上次同步",
  media_only: "仅抓取媒体列表，纯文字帖和回复可能缺失",
  posts_only: "已读取普通帖子列表，可能缺少本人回复",
  unparsed_records: "有记录待解析",
  observed: "已观察",
  in_progress: "进行中",
  unattempted: "尚未开始",
  invalid_cursor: "游标失效",
  queued: "排队中",
  pending: "等待中",
  running: "进行中",
  completed: "已完成",
  done: "已完成",
  succeeded: "已完成",
  success: "已完成",
  failed: "失败",
  partial: "部分完成",
  retry: "等待重试",
  paused: "已暂停",
  waiting: "等待中",
  active: "启用",
  manual: "手动",
  blocked: "受阻",
  disabled: "已暂停",
  syncing: "同步中",
  manual_pause: "手动暂停",
  needs_input: "需要处理",
  unavailable: "不可用",
};
const typeNames = {
  reading_export: "作者离线包",
  timeline: "账号时间线",
  status: "抓取帖子",
  window: "补全时间段",
  download: "下载媒体",
  gc: "清理文件",
  import: "导入文件",
  capture: "保存帖子",
  target: "归档账号",
  media: "下载媒体",
  sync: "同步来源",
  reconcile: "核对归档",
  account: "归档账号",
  public_post: "保存公开帖子",
};
const textState = (state) => stateNames[state] || state;

function Intake({ refresh, paidSearchConfigured }) {
  const [plan, setPlan] = useState(null);
  const [mode, setMode] = useState("json");
  const [busy, setBusy] = useState(false);
  const [file, setFile] = useState(null);
  const [enrich, setEnrich] = useState(false);
  const [since, setSince] = useState("");
  const [until, setUntil] = useState("");
  const [consent, setConsent] = useState(false);
  const fromFile = mode === "json" || mode === "collection";
  const [value, setValue] = useState("");
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const picker = useRef(null);
  const switchMode = (next) => {
    setMode(next);
    setPlan(null);
    setError("");
    setMessage("");
    setValue("");
    setFile(null);
    setEnrich(false);
    setConsent(false);
  };
  async function submit(event, request) {
    event?.preventDefault();
    if (!request && (mode === "url" || mode === "handle")) {
      try {
        setError("");
        setPlan(planFor(value));
      } catch (e) {
        setError(e.message);
      }
      return;
    }
    const strategies = request?.strategies;
    if (busy) return;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      if (fromFile) {
        if (!file) throw new Error("请先选择归档文件。");
        if (mode === "collection") {
          const result = await mutate("/import-collection", "POST", {
            text: await file.text(),
            enrich,
          });
          setMessage(
            typeof result.saved === "number"
              ? `已保存 ${result.saved} 条收藏记录。`
              : "官方收藏文件已导入。",
          );
        } else {
          let data;
          const text = await file.text();
          try {
            data = JSON.parse(text);
          } catch {
            if (/^\[xkit\] channel=/m.test(text)) data = { xkitFile: text };
            else throw new Error("无法解析 JSON。请检查文件格式后重新选择。");
          }
          if (!data || (!data.xkitFile && !Array.isArray(data.posts)))
            throw new Error("文件中需要一个 posts 数组。");
          const result = await mutate("/import", "POST", data);
          setMessage(
            `文件已导入，保存 ${result.saved} 条，跳过已排除的 ${result.excluded} 条。${result.unidentified ? `另有 ${result.unidentified} 条 RSS 记录缺少帖子 ID。` : ""}`,
          );
        }
        setFile(null);
        if (picker.current) picker.current.value = "";
      } else if (mode === "url") {
        const result = await mutate("/capture", "POST", {
          url: value.trim(),
          strategies,
        });
        setValue("");
        setMessage(
          result.linked
            ? "正在关联已有归档。"
            : result.duplicate
              ? "此帖已添加过，已跳过重复抓取。可在帖子菜单更新归档快照。"
              : "已提交帖子链接，可在抓取管理中查看进度。",
        );
      } else if (mode === "window") {
        const result = await mutate("/backfill", "POST", {
          handle: value.trim(),
          since,
          until,
          confirmPaid: consent,
        });
        setMessage(`历史搜索任务 ${result.id} · ${textState(result.state)}。`);
        setConsent(false);
      } else {
        const result = await mutate("/targets", "POST", {
          handle: value.trim().replace(/^@/, ""),
          strategies,
        });
        setValue("");
        setMessage(
          result.linked
            ? "正在关联已有归档。"
            : result.duplicate
              ? "此账号已在同步列表中。"
              : "账号来源已保存。",
        );
      }
      refresh();
    } catch (e) {
      setError(e.message);
    } finally {
      setPlan(null);
      setBusy(false);
    }
  }
  return (
    <section className={panel} aria-label="添加归档">
      <div
        className="grid grid-cols-5 border-b border-line"
        role="group"
        aria-label="归档方式"
      >
        {methods.map(({ id, name, icon }) => (
          <button
            key={id}
            type="button"
            className="flex min-h-16 min-w-0 items-stretch justify-center text-[13px] text-secondary hover:bg-surface aria-pressed:font-bold aria-pressed:text-content sm:text-sm"
            aria-label={name}
            aria-pressed={mode === id}
            disabled={busy}
            onClick={() => switchMode(id)}
          >
            <span className="relative flex flex-col items-center justify-center gap-1 px-1">
              <Icon icon={icon} size={18} />
              {id === "collection" ? (
                <>
                  <span className="sm:hidden">官方收藏</span>
                  <span className="hidden sm:block">{name}</span>
                </>
              ) : id === "window" ? (
                <>
                  <span className="sm:hidden">历史搜索</span>
                  <span className="hidden sm:block">{name}</span>
                </>
              ) : (
                name
              )}
              {mode === id && (
                <span className="absolute inset-x-0 bottom-0 h-1 rounded-full bg-accent" />
              )}
            </span>
          </button>
        ))}
      </div>
      <form className="px-4 pb-4" onSubmit={submit}>
        {fromFile ? (
          <>
            <p className="my-3 text-[13px] text-secondary">
              {mode === "json"
                ? "选择归档 JSON 或 muse-xkit 的时间线导出文件。"
                : "从 X 官方数据导出包中选择 like.js 或 bookmark.js。原始文件会按文本解析。"}{" "}
            </p>
            <label className="relative flex min-h-20 items-center justify-center gap-3 rounded-xl border border-dashed border-outline p-4 hover:bg-surface text-center wrap-anywhere text-secondary focus-within:outline-2 focus-within:outline-accent [&>input]:absolute [&>input]:inset-0 [&>input]:size-full [&>input]:cursor-pointer [&>input]:opacity-0">
              <Icon icon="lucide:upload" size={24} />
              <span>
                {file
                  ? file.name
                  : mode === "json"
                    ? "选择 JSON 文件"
                    : "选择收藏文件"}
              </span>
              <input
                type="file"
                disabled={busy}
                ref={picker}
                accept={
                  mode === "json"
                    ? ".json,application/json"
                    : ".js,.json,text/javascript,application/json"
                }
                aria-label={mode === "json" ? "选择 JSON 文件" : "选择收藏文件"}
                onChange={(event) => setFile(event.target.files?.[0] || null)}
              />
            </label>
            {mode === "collection" && (
              <label className="mt-3 flex min-h-10 items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={enrich}
                  onChange={(event) => setEnrich(event.target.checked)}
                />
                为导入记录排队补全公开内容
              </label>
            )}
          </>
        ) : (
          <label className="mt-4 block text-[13px] font-medium text-secondary">
            {mode === "url" ? "X 帖子链接" : "X 用户名"}
            <input
              className={field}
              required
              type={mode === "url" ? "url" : "text"}
              autoComplete="off"
              placeholder={
                mode === "url" ? "https://x.com/用户名/status/…" : "@用户名"
              }
              value={value}
              readOnly={!!plan}
              onChange={(event) => {
                setValue(event.target.value);
                setConsent(false);
              }}
            />
          </label>
        )}
        {mode === "window" && (
          <div className="mt-3 grid gap-3 text-sm">
            <div className="grid gap-3 sm:grid-cols-2">
              <label>
                开始日期（UTC）
                <input
                  required
                  type="date"
                  className={field}
                  value={since}
                  onChange={(e) => {
                    setSince(e.target.value);
                    setConsent(false);
                  }}
                />
              </label>
              <label>
                结束日期（UTC，不含当日）
                <input
                  required
                  type="date"
                  className={field}
                  value={until}
                  onChange={(e) => {
                    setUntil(e.target.value);
                    setConsent(false);
                  }}
                />
              </label>
            </div>
            {paidSearchConfigured ? (
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={consent}
                  onChange={(e) => setConsent(e.target.checked)}
                />
                我同意为这个时间段使用 TwitterAPI.io 付费搜索。
              </label>
            ) : (
              <p className="text-secondary">
                配置 TwitterAPI.io 密钥并重启服务后可提交历史搜索。
              </p>
            )}
          </div>
        )}
        {plan && (
          <CapturePlan
            rows={plan}
            busy={busy}
            cancel={() => setPlan(null)}
            onConfirm={(data) => submit(null, data)}
          />
        )}
        <button
          hidden={!!plan}
          className={primary + " mt-3"}
          type="submit"
          disabled={
            busy ||
            (fromFile ? !file : !value.trim()) ||
            (mode === "window" &&
              (!paidSearchConfigured ||
                !consent ||
                !since ||
                !until ||
                since >= until))
          }
        >
          {busy
            ? "正在提交…"
            : {
                json: "导入文件",
                collection: "导入收藏",
                url: "保存帖子",
                handle: "添加账号",
                window: "提交历史搜索",
              }[mode]}
        </button>
        {error && <ErrorBox text={error} />}
        {message && (
          <p
            className="mt-3 flex items-center gap-2 text-[13px] text-link"
            role="status"
          >
            <Icon icon="lucide:check" size={16} />
            {message}
          </p>
        )}
      </form>
    </section>
  );
}

function TaskList({ jobs, coverage = [], refresh }) {
  const mediaOnly = new Set(
    coverage.filter((w) => ["media_only", "posts_only"].includes(w.state)).map((w) => w.jobId),
  );
  const [retrying, setRetrying] = useState({});
  const [error, setError] = useState("");
  async function retry({ id, variantId }) {
    setRetrying((s) => ({ ...s, [id]: true }));
    setError("");
    try {
      await mutate("/jobs/" + encodeURIComponent(id) + "/retry", "POST", {});
      resumeMedia(variantId);
      refresh();
    } catch (e) {
      setError(e.message);
    } finally {
      setRetrying((s) => ({ ...s, [id]: false }));
    }
  }
  if (!jobs.length)
    return (
      <p className={muted + " border-b border-line px-4 pb-4"}>
        还没有归档任务。
      </p>
    );
  return (
    <>
      <ul className={records}>
        {jobs.map((j) => (
          <li key={j.id}>
            <div>
              <b>{typeNames[j.type] || j.type}</b>
              <small title={j.id}>{j.id}</small>
              {j.state === "ready" && j.error === "page_budget" ? (
                <p className="mt-1 text-[13px] text-secondary">已保存断点，自动续抓</p>
              ) : j.error && (
                <p className="mt-1 text-[13px] whitespace-pre-wrap wrap-anywhere text-danger">
                  {textState(j.error)}
                </p>
              )}
            </div>
            <span
              className={
                "shrink-0 text-xs " +
                (j.error && j.error !== "page_budget" ? "text-danger" : "text-secondary")
              }
            >
              {j.state === "succeeded" && mediaOnly.has(j.id)
                ? stateNames.partial
                : textState(j.state)}
            </span>
            {["paused", "dead_letter"].includes(j.state) && (
              <button
                className={button}
                disabled={retrying[j.id]}
                onClick={() => retry(j)}
              >
                {j.error === "manual_pause"
                  ? "恢复"
                  : j.error === "page_budget"
                    ? "继续"
                    : "重试"}
              </button>
            )}
          </li>
        ))}
      </ul>
      {error && <ErrorBox text={error} />}
    </>
  );
}

export function Manage({ status, refresh }) {
  const [storageRevision, setStorageRevision] = useState(0);
  function refreshAfterCleanup() {
    setStorageRevision((n) => n + 1);
    refresh();
  }
  const active = status.data?.jobs.some((job) =>
    ["ready", "leased"].includes(job.state),
  );
  useEffect(() => {
    if (active) {
      const timer = setTimeout(refresh, 8000);
      return () => clearTimeout(timer);
    }
  }, [active, refresh, status.data]);
  return (
    <>
      <Link
        href="/crawl"
        className="flex items-center gap-3 border-b border-line px-4 py-3 hover:bg-hover"
      >
        <span className="grid size-10 shrink-0 place-items-center rounded-full bg-surface">
          <Icon icon="lucide:download" />
        </span>
        <div className="min-w-0 flex-1">
          <span className="font-bold">抓取管理</span>
          <p className="mt-0.5 text-[13px] text-secondary">
            批量添加帖子和账号，查看评论抓取进度或暂停同步。
          </p>
        </div>
        <Icon
          icon="lucide:chevron-right"
          size={18}
          className="shrink-0 text-secondary"
        />
      </Link>
      {status.data && (
        <section aria-label="媒体获取进度" className="border-b border-line px-4 py-4">
          <MediaProgress data={status.data} refresh={refresh} />
        </section>
      )}
      <StorageUsage revision={storageRevision} />
      <AuthorCleanup refresh={refreshAfterCleanup} />
      <Intake
        refresh={refresh}
        paidSearchConfigured={status.data?.paidSearchConfigured}
      />
      <div className="flex items-center justify-between gap-2 px-4 pt-4 pb-3">
        <div>
          <h2 className="text-[17px] font-bold">归档任务</h2>
          {status.data && (
            <p className="mt-1 text-[13px] text-secondary">
              {status.data.posts} 条帖子 · {status.data.accounts} 位作者
            </p>
          )}
        </div>
        <button
          type="button"
          className={textButton + " min-h-9 shrink-0"}
          onClick={refresh}
        >
          <Icon icon="lucide:refresh-cw" size={14} />
          刷新
        </button>
      </div>
      {status.error ? (
        <ErrorBox text={status.error} retry={refresh} />
      ) : !status.data ? (
        <Loading />
      ) : (
        <>
          <TaskList
            jobs={status.data.jobs}
            coverage={status.data.coverage}
            refresh={refresh}
          />
          <h2 className="px-4 pt-4 pb-3 text-[17px] font-bold">账号来源</h2>
          {status.data.targets.length ? (
            <ul className={records}>
              {status.data.targets.map((t) => (
                <li key={t.handle + ":" + t.source}>
                  <AuthorIdentity
                    author={t.author}
                    handle={t.handle}
                    href={t.author?.id ? "/authors/" + t.author.id : null}
                  >
                    <small>{providerName(t.source)}</small>
                    <CaptureSettings target={t} refresh={refresh} compact />
                  </AuthorIdentity>
                  <span className="shrink-0 text-xs text-secondary">
                    {t.state === "waiting" && t.capturePolicy?.scheduled === false ? "单次同步" : textState(t.state)}
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <p className={muted + " border-b border-line px-4 pb-4"}>
              还没有添加账号来源。
            </p>
          )}
          {status.data.coverage?.length > 0 && (
            <>
              <h2 className="px-4 pt-4 pb-3 text-[17px] font-bold">采集进度</h2>
              <ul className={records}>
                {status.data.coverage.map((w) => (
                  <li key={w.scope}>
                    <div>
                      <b>
                        {typeNames[w.mode] || "历史记录"}{" "}
                        {w.target &&
                          (w.mode === "status" ? w.target : "@" + w.target)}
                      </b>
                      <small>
                        {providerName(w.provider)} · 成功读取 {w.pages} 页 ·{" "}
                        {textState(w.state)}
                        {w.jobState &&
                        w.jobState !== w.state &&
                        !(
                          ["media_only", "posts_only"].includes(w.state) &&
                          w.jobState === "succeeded"
                        )
                          ? " · " + textState(w.jobState)
                          : ""}
                      </small>
                      {w.error && (
                        <small className="text-danger">
                          {/^http_\d{3}$/.test(w.error)
                            ? "来源返回 HTTP " + w.error.slice(5)
                            : textState(w.error)}
                        </small>
                      )}
                      {w.requestedFrom && w.requestedUntil && (
                        <small>
                          请求日期（UTC） {w.requestedFrom.slice(0, 10)} 至{" "}
                          {w.requestedUntil.slice(0, 10)} 前
                        </small>
                      )}
                      <small>
                        {w.observedFrom && w.observedUntil
                          ? "已观察帖子（UTC） " +
                            w.observedFrom.slice(0, 19).replace("T", " ") +
                            " 至 " +
                            w.observedUntil.slice(0, 19).replace("T", " ")
                          : "尚无可确认的帖子时间"}
                      </small>
                      <small>更新于 {dateLabel(w.updatedAt, true)}</small>
                    </div>
                  </li>
                ))}
              </ul>
            </>
          )}
        </>
      )}
      <div className="px-4">
        <Organize refresh={refreshAfterCleanup} />
      </div>
    </>
  );
}
