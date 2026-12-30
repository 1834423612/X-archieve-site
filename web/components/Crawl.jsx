"use client";

import Link from "next/link";
import { CapturePlan, planFor } from "./CapturePlan";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Cooldowns, QueueActivity, TimelineRequests } from "./QueueActivity";
import { useQueueData } from "./useQueueData";
import { QueuePerformance } from "./QueuePerformance";
import { api } from "./client";
import { usePanelTabs, useViewState } from "./useViewMemory";
import { useSession } from "./SessionGate";
import { JobRow, TargetRow } from "./CrawlRows";
import {
  matchPrivate,
  PrivateDialog,
  PrivateFilter,
  PrivateList,
  usePrivateActions,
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
  queued: "没有排队中的任务",
  first: "当前没有首次抓取任务",
  running: "目前没有正在抓取的任务",
  tracked: "当前没有跟踪中的任务",
  retry: "没有等待自动重试的任务",
  paused: "没有待处理的任务",
  partial: "当前没有待补齐的任务",
  done: "还没有完成的任务",
  targets: "还没有同步账号",
};

function PoolCapacity({ capacity }) {
  if (!capacity) return null;
  const { accounts, workersAuto, rpmAuto, capped } = capacity;
  const setting = workersAuto && rpmAuto
    ? "并发和每分钟请求上限"
    : workersAuto ? "并发上限" : "每分钟请求上限";
  if (!accounts) {
    return <p>小号池容量未同步，{setting}暂用保守值。</p>;
  }
  return (
    <p>
      小号池已同步 <strong className="font-semibold">{accounts}</strong> 个账号，
      {setting}自动调整{capped && "，已达本机并发上限"}。
    </p>
  );
}

function SourceLimits({ data }) {
  const { sourceWorkers, poolEnabled, poolWorkers, poolRpm, officialInterval } = data;
  const limits = [
    sourceWorkers > 0 && `官方并发上限 ${sourceWorkers} 路`,
    poolEnabled && poolWorkers > 0 && `小号池并发上限 ${poolWorkers} 路`,
    poolEnabled && poolRpm > 0 && `全池每分钟最多 ${poolRpm} 次请求`,
  ].filter(Boolean);
  const intervals = [
    Number.isFinite(officialInterval) && officialInterval > 0 &&
      `官方最短间隔 ${Number(officialInterval.toFixed(3))} 秒`,
    data.dualSource && data.mirrorInterval > 0 &&
      `自建最短间隔 ${data.mirrorInterval} 秒`,
  ].filter(Boolean);
  return (
    <>
      {poolEnabled && <PoolCapacity capacity={data.poolCapacity} />}
      {limits.length > 0 && <p>{limits.join("，")}。</p>}
      {intervals.length > 0 ? (
        <p>FxEmbed {intervals.join("，")}。剩余额度偏低时自动放慢。</p>
      ) : data.dualSource && data.interval > 0 ? (
        <p>FxEmbed 官方与自建来源各自间隔 {data.interval} 秒。</p>
      ) : null}
    </>
  );
}

function Intake({ data, busy, submit }) {
  const [text, setText] = useState("");
  const [plan, setPlan] = useState(null);
  const [planError, setPlanError] = useState("");
  const count = text.split(/\r?\n/).filter((line) => line.trim()).length;
  const locked = busy || count < 1 || count > 50;
  return (
    <form
      className="grid grid-cols-[auto_1fr] items-center gap-y-1 px-4 pt-3 pb-1.5"
      onSubmit={async (e) => {
        e.preventDefault();
        if (locked || plan) return;
        try {
          setPlanError("");
          setPlan(planFor(text));
        } catch (err) {
          setPlanError(err.message);
        }
      }}
    >
      {plan && (
        <div className="col-span-full min-w-0">
          <CapturePlan
            rows={plan}
            busy={busy}
            cancel={() => setPlan(null)}
            onConfirm={async (payload) => {
              if (await submit(payload)) {
                setText("");
                setPlan(null);
              }
            }}
          />
        </div>
      )}
      {planError && (
        <p role="alert" className="col-span-full text-sm text-danger">
          {planError}
        </p>
      )}
      <div hidden={!!plan} className="col-span-full flex items-start gap-3">
        <label
          htmlFor="crawl-input"
          className="grid size-10 shrink-0 cursor-text place-items-center rounded-full bg-content text-canvas"
        >
          <Icon icon="lucide:download" size={21} />
        </label>
        <div className="group min-w-0 flex-1">
          <textarea
            id="crawl-input"
            className="block max-h-56 min-h-10 w-full resize-none bg-transparent pt-1.5 text-[17px] leading-6 text-content caret-accent placeholder:text-secondary focus-visible:outline-none sm:text-[19px] [field-sizing:content]"
            rows={1}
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
            className="border-b border-line pb-2 text-[13px] text-secondary group-focus-within:border-accent"
          >
            每行一项，最多 50 项。下一步可为每个账号选择同步频率。
          </p>
        </div>
      </div>
      <div
        hidden={!!plan}
        className="z-10 col-start-2 row-start-2 flex flex-wrap items-center justify-end gap-x-1 self-start justify-self-end sm:gap-x-4"
      >
        <Link href="/manage" className={textButton}>
          <Icon icon="lucide:file-up" size={17} />
          导入文件
        </Link>
        <div className="flex items-center gap-1 sm:gap-3">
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
      <details
        hidden={!!plan}
        className="col-start-1 row-start-2 text-[13px] leading-5 text-secondary open:col-span-full"
      >
        <summary className="flex min-h-10 w-fit list-none items-center gap-1.5 hover:text-link">
          <Icon icon="lucide:globe-2" size={15} />
          {(data?.dualSource || data?.poolEnabled) && (
            <span className="shrink-0 font-medium text-link">
              {data.dualSource && data.poolEnabled ? "三源" : "双源"}并行
            </span>
          )}
          <span
            className={
              data?.dualSource || data?.poolEnabled ? "hidden sm:inline" : ""
            }
          >
            公开来源与隐私
          </span>
          <Icon icon="lucide:chevron-down" size={14} />
        </summary>
        <div className="space-y-1.5 py-2">
          <p>
            公开抓取会向 FxEmbed 提交帖子 ID 或账号。官方直连使用
            api.fxtwitter.com。启用限流协调后，会另向 Worker 查询冷却状态。
            媒体来源会收到下载端的 IP。查看本页只读取本地记录。
          </p>
          {data?.paidFallback && (
            <p>公开来源持续出错时，服务器可能改用 TwitterAPI.io，产生费用。</p>
          )}
          {data && <SourceLimits data={data} />}
          {data?.dualSource && (
            <p>
              官方与自建来源可同时抓取不同账号，分别限流。每个来源沿自己的断点翻页，同一账号按顺序处理。
            </p>
          )}
          {data?.poolEnabled && (
            <>
              <p>
                官方和小号池共享公开任务。双方空闲时尽量平分新任务，一方忙碌或限流时，另一方可接手符合条件的任务。
              </p>
              <p>
                帖子、媒体和评论都能翻页，双方沿各自的断点继续。旧版号池无法翻页的评论由官方重新核对。
                {data.poolArticles === true && "小号池也可补抓公开文章。"}
                池内任一账号收到限流提示，整个池暂停。
              </p>
            </>
          )}
          {data && (
            <p>
              首次添加的账号和单帖优先抓取。评论复查任务保存当前页后让位，稍后从断点继续。
              每轮最多 {data.pageBudget} 页。账号每{" "}
              {data.syncSeconds % 60 === 0
                ? data.syncSeconds / 60 + " 分钟"
                : data.syncSeconds + " 秒"}{" "}
              同步一次。
            </p>
          )}
          <p>
            有效断点可继续翻页。原帖已保存且没有可读的下一页时，回复数量差异只作记录。暂停会保留备份，已发出的请求仍可能完成。
          </p>
        </div>
      </details>
      {data?.paidFallback && (
        <p className="col-span-full text-[13px] text-secondary">
          FxEmbed · 已启用付费备用来源
        </p>
      )}
    </form>
  );
}

function summary({ queued, added, duplicates, excluded, linked = 0 }) {
  return (
    [
      queued && "已加入 " + queued + " 条帖子",
      added && "新增 " + added + " 个同步账号",
      linked && "正在关联已有归档 " + linked + " 项",
      duplicates > linked && "跳过 " + (duplicates - linked) + " 个重复项",
      excluded && "跳过 " + excluded + " 条已排除的帖子",
    ]
      .filter(Boolean)
      .join("，") + "。"
  );
}

const defaultView = { filter: "all", page: 1 };
const runLabels = {
  paused: "一键重试",
  queued: "全部启动",
  retry: "全部重试",
  active: "全部启动",
  partial: "全部补抓",
};

function runSummary({ queued, waiting, skipped, blocked }) {
  const message = queued ? "已重新排队 " + queued + " 项" : "没有可重新排队的任务";
  const reasons = [
    blocked?.restricted && "受限 " + blocked.restricted + " 项",
    blocked?.review && "疑似停用，需单独核实 " + blocked.review + " 项",
    blocked?.superseded && "已有更新任务 " + blocked.superseded + " 项",
    blocked?.other && "其他 " + blocked.other + " 项",
  ].filter(Boolean).join("、");
  return [
    message,
    waiting && "其中 " + waiting + " 项需等待限流或冷却解除",
    skipped && "跳过 " + skipped + " 项" + (reasons ? "（" + reasons + "）" : ""),
  ].filter(Boolean).join("，") + "。";
}

const emptyPins = [];
function validPins(value) {
  return (
    Array.isArray(value) &&
    value.length <= 5 &&
    new Set(value).size === value.length &&
    value.every((id) => typeof id === "string" && /^[1-9]\d{0,18}$/.test(id))
  );
}
function validQueueView(value) {
  return (
    typeof value?.filter === "string" &&
    (Object.hasOwn(filters, value.filter) ||
      ["private", "retry", "queued", "running", "first", "tracked"].includes(
        value.filter,
      )) &&
    Number.isInteger(value.page) &&
    value.page >= 1 &&
    value.page <= 9999999 &&
    (value.pages == null ||
      (typeof value.pages === "object" &&
        Object.values(value.pages).every(
          (page) => Number.isInteger(page) && page >= 1 && page <= 9999999,
        ))) &&
    (!["targets", "private", "tracked"].includes(value.filter) ||
      value.page === 1)
  );
}

export function Crawl({ onChange }) {
  const { user } = useSession();
  const scope = [user.id, user.role, Number(!!user.canViewProtected)].join(".");
  const [view, setView, ready] = useViewState(
    "crawl." + scope,
    defaultView,
    validQueueView,
  );
  const { filter, page } = view;
  const privateOnly = filter === "private";
  const [privateId, setPrivateId] = useState(null);
  const [pins, setPins, pinsReady] = useViewState(
    "crawl-pins." + scope,
    emptyPins,
    validPins,
    { sessionOnly: true },
  );
  const tracked = filter === "tracked";
  const {
    data,
    summary: previous,
    opening,
    error,
    updated,
    refresh,
    refreshing,
  } = useQueueData(filter, page, ready && pinsReady, pins, scope, privateOnly || !!privateId);
  function track(job) {
    const id = String(job.id);
    const pinned = pins.includes(id);
    const full = !pinned && pins.length >= 5;
    const label = pinned
      ? "取消跟踪任务"
      : full
        ? "已跟踪 5 项，请先取消一项"
        : "跟踪任务";
    return (
      <button
        type="button"
        className={iconButton + " aria-pressed:text-link disabled:opacity-40"}
        disabled={full}
        aria-label={label + " " + id}
        title={label}
        aria-pressed={pinned}
        onClick={() =>
          setPins(pinned ? pins.filter((k) => k !== id) : [...pins, id])
        }
      >
        <Icon icon={pinned ? "lucide:pin-off" : "lucide:pin"} size={17} />
      </button>
    );
  }
  useEffect(() => {
    // The server clamps old page numbers when a live queue shrinks.
    if (data?.page > 0 && data.page < page)
      setView({ ...view, page: data.page });
  }, [data, page, view, setView]);
  const session = data?.privateFx;
  const selected = session?.targets.find((item) => item.id === privateId);
  const privateActions = usePrivateActions(session, refresh);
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
  // A slow submission must not navigate away from a newer selection or
  // rewrite the history of a different screen after leaving this one.
  const selection = useRef(0);
  useLayoutEffect(() => {
    return () => { selection.current++; };
  }, [filter, page]);
  const switchTo = usePanelTabs(filter, (next, reset = false) => {
    const first = reset || next === filter || ["private", "targets", "tracked"].includes(next);
    setView({
      filter: next,
      previousFilter: next === "private" ? filter : undefined,
      page: first ? 1 : (view.pages?.[next] ?? 1),
      pages: { ...view.pages, [filter]: page },
    });
    setNotice(null);
  });
  async function act(path, message, body = {}, reportError) {
    if (busy) return false;
    const started = selection.current;
    const queueAction = path.startsWith("/jobs/") || !!body.refresh;
    let latest = false;
    setBusy(true);
    setNotice(null);
    // A lost acknowledgement must not lock the form forever. Give these
    // scheduling commands the full proxy timeout and never repeat a write.
    const controller = new AbortController();
    const deadline = setTimeout(() => controller.abort(), 125_000);
    try {
      const result = await api(path, {
        method: "POST",
        body: JSON.stringify(body),
        signal: controller.signal,
      });
      const stillHere = started === selection.current;
      if (body.anchorPostId) {
        if (result.excluded)
          throw new Error("该帖子已排除，请换一条公开帖子。");
        if (!result.queued && !result.added)
          throw new Error("账号已有任务或状态已变更，请刷新后查看。");
        if (stillHere) switchTo("all", true);
      } else if (stillHere && path === "/crawl" && !body.refresh) {
        switchTo(result.added && !result.queued ? "targets" : "all", true);
      }
      setNotice({
        run: queueAction,
        text: path === "/jobs/force-run" ? runSummary(result) : message || summary(result),
      });
      latest = stillHere && path === "/crawl" && !body.refresh && !!(result.queued || result.added);
      onChange?.();
      return true;
    } catch (e) {
      const error = controller.signal.aborted || e instanceof TypeError
        ? "操作结果未确认，请先核对队列。系统不会自动重复提交。"
        : e.message;
      if (queueAction)
        setNotice({ run: true, error });
      else if (reportError) reportError(error);
      else setNotice({ error });
      return false;
    } finally {
      clearTimeout(deadline);
      setBusy(false);
      refresh(latest);
    }
  }
  // Keep the live summary mounted while another tab's rows are loading.
  const dashboard = data ?? previous;
  const targets = filter === "targets";
  const rows = targets
    ? data?.targets
    : tracked
      ? data?.jobs?.filter((job) => pins.includes(String(job.id)))
      : data?.jobs;
  const retrying = filter === "retry";
  const viewName =
    {
      all: "全部记录",
      active: "未完成",
      paused: "待处理",
      done: "已完成",
      partial: "待补齐",
      queued: "排队中",
      first: "首次抓取",
      running: "抓取中",
      retry: "等待重试",
      tracked: "跟踪任务",
      targets: "账号同步",
      private: session?.targets.some((item) => item.reason === "sources_forbidden")
        ? "登录与核实"
        : "需登录",
    }[filter] ?? "抓取队列";
  const count =
    targets || tracked
      ? rows?.length
      : privateOnly
        ? session?.targets.length
        : retrying
          ? dashboard?.retryCount
          : filter === "first"
            ? dashboard?.breakdown?.first
            : (dashboard?.activity?.[filter] ?? dashboard?.counts?.[filter]);
  const providerUntil =
    Date.parse(dashboard?.providerCoolingUntil) > Date.now()
      ? dashboard.providerCoolingUntil
      : null;
  const mirrorUntil =
    dashboard?.dualSource &&
    Date.parse(dashboard.mirrorCoolingUntil) > Date.now()
      ? dashboard.mirrorCoolingUntil
      : null;
  const poolUntil =
    dashboard?.poolEnabled &&
    Date.parse(dashboard.poolCoolingUntil) > Date.now()
      ? dashboard.poolCoolingUntil
      : null;
  const publicCooldowns = [
    providerUntil,
    ...(dashboard?.dualSource ? [mirrorUntil] : []),
    ...(dashboard?.poolEnabled ? [poolUntil] : []),
  ];
  const allWaiting = publicCooldowns.every(Boolean)
    ? publicCooldowns.reduce((a, b) => Date.parse(a) < Date.parse(b) ? a : b)
    : null;
  function paginate(next) {
    setView({ ...view, page: next });
    toolbar.current?.scrollIntoView({ block: "start" });
  }
  return (
    <>
      <section className="border-b border-line" aria-label="添加抓取任务">
        <Intake
          data={dashboard}
          busy={busy}
          submit={(payload) => act("/crawl", null, payload)}
        />
        {notice && !notice.run && (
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
      <section aria-label="抓取队列" className="[overflow-anchor:none]">
        <div
          ref={toolbar}
          className="flex min-h-12 scroll-mt-14 items-center justify-between gap-2 px-4 pt-1"
        >
          <h2 className="shrink-0 text-base font-bold sm:text-[17px]">
            {viewName}
            <span className="ml-1.5 text-[13px] font-normal tabular-nums text-secondary">
              {count?.toLocaleString("zh-CN")}
            </span>
          </h2>
          <div className="flex min-w-0 items-center gap-0.5 text-[13px] text-secondary">
            {updated && (
              <span className="truncate tabular-nums max-[360px]:hidden">
                <span className="max-[450px]:hidden">
                  {error ? "上次更新 " : "更新于 "}
                </span>
                {updated.toLocaleTimeString("zh-CN", { hour12: false })}
              </span>
            )}
            <button
              type="button"
              aria-label={
                tracked ? "退出跟踪" : "查看跟踪任务 " + pins.length + " 项"
              }
              aria-pressed={tracked}
              title="查看跟踪任务（最多 5 项）"
              className="flex min-h-10 shrink-0 items-center gap-1 rounded-full px-2 hover:bg-surface aria-pressed:font-bold aria-pressed:text-link"
              onClick={() => switchTo(tracked ? "all" : "tracked")}
            >
              <Icon icon="lucide:pin" size={15} />
              <span>跟踪 {pins.length || ""}</span>
            </button>
            <button
              type="button"
              className={iconButton}
              aria-label="刷新抓取状态"
              title="刷新抓取状态"
              onClick={() => refresh()}
              disabled={refreshing}
            >
              <Icon
                icon="lucide:refresh-cw"
                className={refreshing ? "motion-safe:animate-spin" : ""}
                size={17}
              />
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
        {notice?.run && (
          <div className="sticky top-[102px] z-10 flex items-center gap-2 border-b border-line bg-canvas py-1 pr-2 pl-4 text-[13px]">
            <p
              className={
                "flex-1 " + (notice.error ? "text-danger" : "text-link")
              }
              role={notice.error ? "alert" : "status"}
            >
              {notice.error || notice.text}
            </p>
            <button
              type="button"
              className={iconButton}
              aria-label="关闭运行提示"
              onClick={() => setNotice(null)}
            >
              <Icon icon="lucide:x" size={16} />
            </button>
          </div>
        )}
        {runLabels[filter] && (
          <div
            role="group"
            aria-label="跨页运行"
            className="border-b border-line px-4 py-3 text-[13px] leading-5"
          >
            <div className="flex items-center justify-between gap-3">
              <div>
                <h3 className="text-[15px] font-bold">
                  {viewName}
                  {data?.pages > 1
                    ? " · 全部 " + data.pages + " 页"
                    : " · 全部任务"}
                </h3>
                <p className="mt-0.5 text-secondary">
                  优先安排可运行的任务。跳过手动暂停、受限和执行中的任务，限流仍生效。
                </p>
              </div>
              <button
                type="button"
                className={primary + " shrink-0 disabled:opacity-50"}
                disabled={busy || !data || !!error || !rows?.length}
                onClick={() => act("/jobs/force-run", null, { filter })}
              >
                <Icon icon="lucide:rotate-cw" size={16} />
                {runLabels[filter]}
              </button>
            </div>
          </div>
        )}
        {filter === "partial" && (
          <p className="border-b border-line bg-surface px-4 py-3 text-[13px] leading-5 text-secondary">
            这里只列出仍需补抓的最新任务。原帖已保存、仅回复数量有差异的任务归入「已完成」，可在任务详情查看记录。
          </p>
        )}
        {dashboard &&
          ["all", "active", "retry", "queued", "running", "first"].includes(filter) && (
            <QueueActivity
              data={dashboard}
              opening={opening}
              until={allWaiting}
              retrying={retrying}
              filter={filter}
              select={(key) => switchTo(filter === key ? "all" : key)}
              toggle={() => switchTo(retrying ? "all" : "retry")}
            />
          )}
        {dashboard && filter !== "done" && (
          <Cooldowns
            until={providerUntil}
            dualSource={dashboard.dualSource && !privateOnly}
            mirrorUntil={mirrorUntil}
            poolEnabled={privateOnly ? undefined : dashboard.poolEnabled}
            poolUntil={privateOnly ? null : poolUntil}
            runningSources={dashboard.runningSources}
            currentWork={privateOnly ? null : dashboard.currentWork}
            routes={privateOnly ? [] : dashboard.routeCooldowns}
          />
        )}
        <QueuePerformance data={dashboard} stale={!!error}>
          {!privateOnly && (
            <TimelineRequests rows={dashboard?.timelineRequests} />
          )}
        </QueuePerformance>
        {session && (
          <PrivateFilter
            session={session}
            providerUntil={providerUntil}
            selected={privateOnly}
            toggle={() => {
              const previous = view.previousFilter;
              const restore =
                previous !== "private" &&
                validQueueView({ filter: previous, page: 1 });
              switchTo(privateOnly ? (restore ? previous : "all") : "private");
            }}
          />
        )}
        {error && (
          <div className="px-4">
            <ErrorBox text={error} retry={refresh} />
          </div>
        )}
        {tracked && pins.length > 0 && data && rows.length < pins.length && (
          <button
            className={textButton}
            onClick={() =>
              setPins(
                pins.filter((id) => rows.some((job) => String(job.id) === id)),
              )
            }
          >
            清除 {pins.length - rows.length} 项不可见的跟踪记录
          </button>
        )}
        {!data ? (
          !error && <Loading />
        ) : privateOnly ? (
          session ? (
            <PrivateList
              session={session}
              policies={data.privatePolicies}
              refresh={() => refresh()}
              providerUntil={providerUntil}
              open={setPrivateId}
              busy={busy || !!privateActions.pending}
              retryPublic={(id) =>
                act("/jobs/" + id + "/retry", "已交回公开队列重试。")
              }
            />
          ) : (
            <div className="flex items-center gap-3 p-4 text-sm text-secondary">
              <p role="status">个人会话暂不可用，将自动刷新。</p>
              <button className={textButton} disabled={refreshing} onClick={() => refresh()}>
                重试
              </button>
            </div>
          )
        ) : rows.length ? (
          <ul>
            {targets
              ? rows.map((target) => (
                  <TargetRow
                    onPolicyChange={() => refresh()}
                    key={target.handle}
                    target={target}
                    providerUntil={allWaiting}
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
                    filter={filter}
                    tracking={track(job)}
                    dualSource={data.dualSource || data.poolEnabled}
                    openPrivate={openPrivate(job)}
                    busy={busy}
                    act={act}
                    providerUntil={
                      job.readySources?.length
                        ? null
                        : job.requestSource === "pool"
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
              {tracked
                ? "点击任务旁的图钉，最多同时跟踪 5 项。跟踪不改变执行顺序。"
                : targets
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
          actions={privateActions}
          close={() => setPrivateId(null)}
        />
      )}
    </>
  );
}
