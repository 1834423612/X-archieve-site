"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { Cooldowns, QueueActivity, TimelineRequests } from "./QueueActivity";
import { api, mutate } from "./client";
import { useViewState } from "./useViewMemory";
import { JobRow, TargetRow } from "./CrawlRows";
import {
  matchPrivate,
  PrivateDialog,
  PrivateFilter,
  PrivateList,
  usePrivateAccess,
} from "./PrivateFx";
import Icon from "./Icon";
import { ErrorBox, Loading } from "./Shared";
import { iconButton, primary, textButton } from "./styles";

const filters = {
  all: "全部",
  active: "未完成",
  paused: "待处理",
  partial: "待补齐",
  done: "已完成",
  targets: "账号",
};
const empty = {
  all: "还没有抓取任务",
  active: "没有排队或执行中的任务",
  retry: "没有等待自动重试的任务",
  paused: "没有待处理的任务",
  partial: "当前没有已知缺口",
  done: "还没有完成的任务",
  targets: "还没有同步账号",
};

function Intake({ data, busy, submit }) {
  const [text, setText] = useState("");
  const count = text.split(/\r?\n/).filter((line) => line.trim()).length;
  const locked = busy || count < 1 || count > 50;
  return (
    <form
      className="px-4 pt-4 pb-3"
      onSubmit={async (e) => {
        e.preventDefault();
        if (!locked && (await submit(text))) setText("");
      }}
    >
      <div className="flex items-start gap-3">
        <label
          htmlFor="crawl-input"
          className="grid size-10 shrink-0 cursor-text place-items-center rounded-full bg-content text-canvas"
        >
          <Icon icon="lucide:download" size={21} />
        </label>
        <div className="group min-w-0 flex-1">
          <textarea
            id="crawl-input"
            className="block max-h-56 min-h-12 w-full resize-none bg-transparent pt-1.5 text-[17px] leading-6 text-content caret-accent placeholder:text-secondary focus-visible:outline-none sm:text-[19px] [field-sizing:content]"
            rows={2}
            aria-label="帖子链接或账号"
            aria-describedby="crawl-hint"
            placeholder="粘贴帖子链接或 @用户名"
            autoComplete="off"
            spellCheck={false}
            autoCapitalize="none"
            disabled={busy}
            value={text}
            maxLength={102400}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (
                (e.ctrlKey || e.metaKey) &&
                e.key === "Enter" &&
                !e.nativeEvent.isComposing
              )
                e.currentTarget.form.requestSubmit();
            }}
          />
          <p
            id="crawl-hint"
            className="mt-1 border-b border-line pb-3 text-[13px] text-secondary group-focus-within:border-accent"
          >
            每行一项，最多 50 项。自动去重，账号定时同步。
          </p>
          <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
            <Link href="/manage" className={textButton}>
              <Icon icon="lucide:file-up" size={17} />
              导入文件
            </Link>
            <div className="ml-auto flex items-center gap-3">
              {count > 0 && (
                <span
                  className={
                    "text-[13px] tabular-nums " +
                    (count > 50 ? "text-danger" : "text-secondary")
                  }
                >
                  {count}/50
                </span>
              )}
              <button type="submit" disabled={locked} className={primary}>
                加入队列
              </button>
            </div>
          </div>
        </div>
      </div>
      <details className="mt-2 text-[13px] leading-5 text-secondary">
        <summary className="flex min-h-9 w-fit list-none items-center gap-1.5 hover:text-link">
          <Icon icon="lucide:globe-2" size={15} />
          {(data?.dualSource || data?.poolEnabled) && (
            <span className="shrink-0 font-medium text-link">
              {data.dualSource && data.poolEnabled ? "三源" : "双源"}并行 ·
            </span>
          )}
          {data?.paidFallback
            ? "FxEmbed · 已启用付费备用来源"
            : "公开来源与隐私"}
          <Icon icon="lucide:chevron-down" size={14} />
        </summary>
        <div className="space-y-1.5 pt-1 pl-5">
          <p>
            抓取时向 FxEmbed 提交帖子 ID
            或账号，下载媒体时内容分发服务会收到服务器
            IP。查看本页只读取本地记录。
          </p>
          {data?.paidFallback && (
            <p>公开来源持续出错时，服务器可能改用 TwitterAPI.io，产生费用。</p>
          )}
          {data?.officialInterval ? (
            <p>
              FxEmbed 官方最短间隔 {Number(data.officialInterval.toFixed(3))} 秒
              {data.dualSource && <>，自建最短间隔 {data.mirrorInterval} 秒</>}
              。剩余额度偏低时自动放慢。
            </p>
          ) : data?.dualSource ? (
            <p>
              FxEmbed 官方与自建来源各自间隔 {data.interval} 秒。
            </p>
          ) : null}
          {data?.dualSource && (
            <p>
              官方与自建来源可同时抓取不同账号，分别限流。每个来源沿自己的断点翻页，同一账号按顺序处理。
            </p>
          )}
          {data?.poolEnabled && (
            <p>
              小号池会主动分担日常公开查询，可读取账号资料和单帖，并独立翻页抓取账号的帖子和媒体列表。会话只读取第一页。池内任一账号收到限流提示，整个池暂停。
            </p>
          )}
          {data && (
            <p>
              {!data.dualSource && <>同批任务错开 {data.interval} 秒，</>}
              每轮最多 {data.pageBudget} 页。账号每{" "}
              {data.syncSeconds % 60 === 0
                ? data.syncSeconds / 60 + " 分钟"
                : data.syncSeconds + " 秒"}{" "}
              同步一次。
            </p>
          )}
          <p>
            每轮结束后，后台会从有效断点继续补抓。来源提供的评论可能不完整。暂停会保留备份，已发出的请求仍可能完成。
          </p>
        </div>
      </details>
    </form>
  );
}

function summary({ queued, added, duplicates, excluded }) {
  return (
    [
      queued && "已加入 " + queued + " 条帖子",
      added && "新增 " + added + " 个同步账号",
      duplicates && "跳过 " + duplicates + " 个重复项",
      excluded && "跳过 " + excluded + " 条已排除的帖子",
    ]
      .filter(Boolean)
      .join("，") + "。"
  );
}

const defaultView = { filter: "all", page: 1 };
function validQueueView(value) {
  return (
    typeof value?.filter === "string" &&
    (Object.hasOwn(filters, value.filter) ||
      ["private", "retry"].includes(value.filter)) &&
    Number.isInteger(value.page) &&
    value.page >= 1 &&
    value.page <= 9999999 &&
    (!["targets", "private"].includes(value.filter) || value.page === 1)
  );
}

function useDashboard(filter, page, ready) {
  const [snapshot, setSnapshot] = useState(null);
  const [revision, setRevision] = useState(0);
  const path =
    "/crawl?filter=" +
    (filter === "targets" ? "all" : filter) +
    "&page=" +
    page;
  useEffect(() => {
    if (!ready) return;
    const controller = new AbortController();
    let timer;
    async function load() {
      let delay = 8000;
      try {
        const data = await api(path, { signal: controller.signal });
        for (const until of [
          data.providerCoolingUntil,
          data.mirrorCoolingUntil,
          data.poolEnabled && data.poolCoolingUntil,
          ...(data.routeCooldowns ?? []).map((route) => route.until),
          data.activity?.nextRetryAt,
          data.activity?.nextQueuedAt,
          data.privateFx?.nextAt,
          data.privateFx?.bindingNextAt,
          ...(data.privateFx?.targets ?? []).map((item) => item.run?.nextAt),
        ]) {
          const wait = Date.parse(until) - Date.now();
          if (wait > 0) delay = Math.min(delay, Math.max(wait, 250));
        }
        if (
          data.privateFx?.activeId ||
          [data.privateFx?.blocked, data.privateFx?.bindingBlocked].some(
            (reason) => reason === "busy" || reason === "interval",
          )
        )
          delay = Math.min(delay, 2000);
        if (!controller.signal.aborted)
          setSnapshot({ path, data, updated: new Date() });
      } catch (error) {
        if (!controller.signal.aborted)
          setSnapshot((prev) => ({
            ...(prev?.path === path ? prev : null),
            path,
            error: error.message,
          }));
      } finally {
        if (!controller.signal.aborted)
          timer = setTimeout(() => {
            if (!document.hidden) load();
          }, delay);
      }
    }
    const visible = () => {
      if (!document.hidden) {
        clearTimeout(timer);
        setRevision((r) => r + 1);
      }
    };
    load();
    document.addEventListener("visibilitychange", visible);
    return () => {
      controller.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [path, revision, ready]);
  return {
    ...(snapshot?.path === path ? snapshot : null),
    refresh: () => setRevision((r) => r + 1),
  };
}

export function Crawl({ onChange }) {
  const [{ filter, page }, setView, ready] = useViewState(
    "crawl",
    defaultView,
    validQueueView,
  );
  const privateOnly = filter === "private";
  const { data, error, updated, refresh } = useDashboard(
    privateOnly ? "all" : filter,
    page,
    ready,
  );
  useEffect(() => {
    // The server clamps old page numbers when a live queue shrinks.
    if (data?.page > 0 && data.page < page)
      setView({ filter, page: data.page });
    if (privateOnly && data && !data.privateFx) setView(defaultView);
  }, [data, page, filter, privateOnly, setView]);
  const [privateId, setPrivateId] = useState(null);
  const session = data?.privateFx;
  const selected = session?.targets.find((item) => item.id === privateId);
  const auth = usePrivateAccess(
    selected?.id ?? (privateOnly ? "list" : null),
    session,
    refresh,
  );
  const previousRun = useRef(null);
  useEffect(() => {
    if (!session) return;
    if (previousRun.current && previousRun.current !== session.activeId)
      onChange?.();
    previousRun.current = session.activeId;
  }, [session, onChange]);
  const openPrivate = matchPrivate(session?.targets, setPrivateId);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState(null);
  const toolbar = useRef(null);
  function switchTo(next) {
    setView({ filter: next, page: 1 });
    setNotice(null);
  }
  async function act(path, message, body = {}, reportError) {
    if (busy) return false;
    setBusy(true);
    setNotice(null);
    try {
      const result = await mutate(path, "POST", body);
      if (body.anchorPostId) {
        if (result.excluded)
          throw new Error("该帖子已排除，请换一条公开帖子。");
        if (!result.queued && !result.added)
          throw new Error("账号已有任务或状态已变更，请刷新后查看。");
        switchTo("all");
      } else if (path === "/crawl") {
        switchTo(result.added && !result.queued ? "targets" : "all");
      }
      setNotice({ text: message || summary(result) });
      onChange?.();
      return true;
    } catch (e) {
      if (reportError) reportError(e.message);
      else setNotice({ error: e.message });
      return false;
    } finally {
      setBusy(false);
      refresh();
    }
  }
  const targets = filter === "targets";
  const rows = targets ? data?.targets : data?.jobs;
  const retrying = filter === "retry";
  const retryCount = data?.retryCount ?? 0;
  const providerUntil =
    Date.parse(data?.providerCoolingUntil) > Date.now()
      ? data.providerCoolingUntil
      : null;
  const mirrorUntil =
    data?.dualSource && Date.parse(data.mirrorCoolingUntil) > Date.now()
      ? data.mirrorCoolingUntil
      : null;
  const poolUntil =
    data?.poolEnabled && Date.parse(data.poolCoolingUntil) > Date.now()
      ? data.poolCoolingUntil
      : null;
  const allWaiting =
    providerUntil &&
    (!data.dualSource || mirrorUntil) &&
    (!data.poolEnabled || poolUntil);
  function paginate(next) {
    setView({ filter, page: next });
    toolbar.current?.scrollIntoView({ block: "start" });
  }
  return (
    <>
      <section className="border-b border-line" aria-label="添加抓取任务">
        <Intake
          data={data}
          busy={busy}
          submit={(text) => act("/crawl", null, { text })}
        />
        {notice && (
          <div className="px-4 pb-3">
            {notice.error ? (
              <ErrorBox text={notice.error} />
            ) : (
              <p role="status" className="text-sm text-link">
                {notice.text}
              </p>
            )}
          </div>
        )}
      </section>
      <section aria-label="抓取队列">
        <div
          ref={toolbar}
          className="flex min-h-12 scroll-mt-14 items-center justify-between gap-2 px-4 pt-1"
        >
          <h2 className="text-[17px] font-bold">
            {targets
              ? "定时同步"
              : privateOnly
                ? "需登录"
                : retrying
                  ? "等待重试"
                  : "抓取队列"}
            {data && (
              <span className="ml-1.5 text-sm font-normal text-secondary">
                {targets
                  ? rows.length
                  : privateOnly
                    ? session?.targets.length
                    : retrying
                      ? retryCount
                      : data.counts[filter]}
              </span>
            )}
          </h2>
          <div className="flex items-center gap-1 text-[13px] text-secondary">
            {updated && (
              <span>
                更新于 {updated.toLocaleTimeString("zh-CN", { hour12: false })}
              </span>
            )}
            <button
              className={iconButton}
              aria-label="刷新抓取状态"
              title="刷新抓取状态"
              onClick={refresh}
            >
              <Icon icon="lucide:refresh-cw" size={17} />
            </button>
          </div>
        </div>
        <div
          className="sticky top-[53px] z-20 grid grid-cols-6 border-b border-line bg-canvas/95 backdrop-blur-md"
          role="group"
          aria-label="筛选抓取任务"
        >
          {Object.entries(filters).map(([key, label]) => (
            <button
              key={key}
              aria-pressed={filter === key}
              className="flex min-h-12 items-stretch justify-center text-[13px] whitespace-nowrap text-secondary hover:bg-surface aria-pressed:font-bold aria-pressed:text-content min-[360px]:text-sm sm:text-[15px]"
              onClick={() => {
                if (toolbar.current?.getBoundingClientRect().top < 50)
                  toolbar.current.scrollIntoView({ block: "start" });
                if (key !== filter || page !== 1) switchTo(key);
              }}
            >
              <span className="relative grid place-items-center px-1">
                {label}
                {filter === key && (
                  <span className="absolute inset-x-0 bottom-0 h-1 rounded-full bg-accent" />
                )}
              </span>
            </button>
          ))}
        </div>
        {filter === "partial" && (
          <p className="border-b border-line bg-surface px-4 py-3 text-[13px] leading-5 text-secondary">
            这里只列出仍缺少帖子或回复的最新记录。补查启动后，任务会移到「未完成」。
          </p>
        )}
        {data && ["all", "active", "retry"].includes(filter) && (
          <QueueActivity
            data={data}
            until={allWaiting}
            retrying={retrying}
            toggle={() => switchTo(retrying ? "all" : "retry")}
          />
        )}
        {data && filter !== "done" && (
          <Cooldowns
            until={providerUntil}
            dualSource={data.dualSource && !privateOnly}
            mirrorUntil={mirrorUntil}
            poolEnabled={privateOnly ? undefined : data.poolEnabled}
            poolUntil={privateOnly ? null : poolUntil}
            runningSources={data.runningSources}
            routes={privateOnly ? [] : data.routeCooldowns}
          />
        )}
        {!privateOnly && <TimelineRequests rows={data?.timelineRequests} />}
        {session && (
          <PrivateFilter
            session={session}
            providerUntil={providerUntil}
            selected={privateOnly}
            toggle={() => switchTo(privateOnly ? "all" : "private")}
          />
        )}
        {error && (
          <div className="px-4">
            <ErrorBox text={error} retry={refresh} />
          </div>
        )}
        {!data ? (
          !error && <Loading />
        ) : privateOnly ? (
          session ? (
            <PrivateList
              session={session}
              providerUntil={providerUntil}
              open={setPrivateId}
              auth={selected ? null : auth}
            />
          ) : (
            <p className="p-4 text-secondary">个人会话暂不可用。</p>
          )
        ) : rows.length ? (
          <ul>
            {targets
              ? rows.map((target) => (
                  <TargetRow
                    key={target.handle}
                    target={target}
                    providerUntil={providerUntil}
                    dualSource={data.dualSource}
                    openPrivate={openPrivate(target)}
                    busy={busy}
                    act={act}
                    onFailures={() => switchTo("paused")}
                  />
                ))
              : rows.map((job) => (
                  <JobRow
                    key={job.id}
                    job={job}
                    dualSource={data.dualSource || data.poolEnabled}
                    openPrivate={openPrivate(job)}
                    busy={busy}
                    act={act}
                    providerUntil={
                      job.requestSource === "pool"
                        ? poolUntil
                        : job.requestSource === "mirror"
                          ? mirrorUntil
                          : providerUntil
                    }
                  />
                ))}
          </ul>
        ) : (
          <div className="mx-auto max-w-[360px] px-6 py-10">
            <h3 className="text-[19px] font-bold">{empty[filter]}</h3>
            <p className="mt-2 text-sm text-secondary">
              {targets
                ? "在上方输入 @用户名，即可定时检查新帖。"
                : filter === "all"
                  ? "在上方粘贴 X 链接。抓取开始后，可在这里查看来源、进度和评论。"
                  : "切换到「全部」查看其他抓取任务。"}
            </p>
          </div>
        )}
        {!targets && !privateOnly && data?.pages > 1 && (
          <div className="flex items-center justify-center gap-5 py-4 text-sm text-secondary">
            <button
              className={textButton}
              disabled={data.page === 1}
              onClick={() => paginate(data.page - 1)}
            >
              上一页
            </button>
            {data.page} / {data.pages}
            <button
              className={textButton}
              disabled={data.page === data.pages}
              onClick={() => paginate(data.page + 1)}
            >
              下一页
            </button>
          </div>
        )}
      </section>
      {selected && (
        <PrivateDialog
          key={[selected.id, selected.kind, selected.target].join(":")}
          item={selected}
          session={session}
          providerUntil={providerUntil}
          auth={auth}
          close={() => setPrivateId(null)}
        />
      )}
    </>
  );
}
