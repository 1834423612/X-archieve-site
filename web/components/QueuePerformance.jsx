"use client";

import { useEffect, useState, useRef } from "react";
import { useViewState } from "./useViewMemory";
import { createPortal } from "react-dom";
import Icon from "./Icon";

const names = { official: "官方", mirror: "自建", pool: "小号池" };
// Keep series independent of theme accents and of which sources are active.
const sourceColors = {
  official: "bg-[#0066ee] [[data-theme=dark]_&]:bg-[#479bff]",
  mirror: "bg-[#f59a00] [[data-theme=dark]_&]:bg-[#ffb522]",
  pool: "bg-[#00954d] [[data-theme=dark]_&]:bg-[#00d679]",
};
const failurePattern =
  "bg-[#dc1747] [[data-theme=dark]_&]:bg-[#ff4164] bg-[repeating-linear-gradient(135deg,transparent_0_2px,rgba(255,255,255,0.65)_2px_3px)]";
const failureText = "text-[#bf123c] [[data-theme=dark]_&]:text-[#ff829c]";
const number = (n) => (n ?? 0).toLocaleString("zh-CN");
const percent = ({ requests, succeeded }) =>
  requests
    ? (succeeded === requests
        ? "100"
        : Math.min(99.9, Math.round((succeeded * 1000) / requests) / 10)) + "%"
    : "—";
const clock = (value) =>
  new Date(value).toLocaleTimeString("zh-CN", { hour12: false });
const amber = "text-amber-800 [[data-theme=dark]_&]:text-amber-400";
const incomingLabels = {
  sync: "账号同步",
  replies: "回复补查",
  history: "历史补抓",
  other: "手动或其他",
};

function syncInterval(seconds) {
  if (seconds % 3600 === 0) return number(seconds / 3600) + " 小时";
  if (seconds % 60 === 0) return number(seconds / 60) + " 分钟";
  return number(seconds) + " 秒";
}

export function Value({ children }) {
  const ref = useRef(null);
  const prior = useRef(children);
  useEffect(() => {
    const node = ref.current;
    if (prior.current === children) return;
    prior.current = children;
    if (
      !node ||
      !node.animate ||
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    )
      return;
    const anim = node.animate(
      [
        { opacity: 0.6, transform: "translateY(2px)" },
        { opacity: 1, transform: "translateY(0)" },
      ],
      { duration: 200, easing: "cubic-bezier(.16,1,.3,1)" },
    );
    return () => anim.cancel();
  }, [children]);
  return (
    <span ref={ref} className="inline-block tabular-nums">
      {children}
    </span>
  );
}

function RequestHistory({ metrics, sources }) {
  const [at, setAt] = useState(null);
  const list = metrics.trend ?? [];
  const pick = list.find((x) => x.at === at);
  const max = Math.max(1, ...list.map((x) => x.requests));
  if (!list.length) return null;
  const selected = pick ?? metrics;
  // Older cached minutes have totals only. Never apportion those requests
  // using the window-wide source ratios.
  const split = pick ? pick.sources : list.some((m) => m.sources);
  return (
    <div
      className="mt-3"
      onPointerLeave={(event) => {
        // A touchscreen synthesizes mouseleave after a tap. Keep its
        // selected minute until the next tap, blur or keyboard dismissal.
        if (event.pointerType === "mouse") setAt(null);
      }}
    >
      <div
        className="flex h-20 items-end gap-0.5"
        role="group"
        aria-label="逐分钟查看请求结果"
      >
        {list.map((m) => {
          const series = m.sources
            ? sources.filter((k) => m.sources[k]?.requests)
            : [];
          return (
            <button
              type="button"
              key={m.at}
              onPointerEnter={(event) => {
                if (event.pointerType === "mouse") setAt(m.at);
              }}
              onFocus={() => setAt(m.at)}
              onClick={() => setAt(m.at)}
              onBlur={() => setAt(null)}
              onKeyDown={(e) => {
                if (e.key === "Escape") setAt(null);
              }}
              aria-label={
                clock(m.at) + " 成功 " + m.succeeded + " 次，失败 " + m.failed + " 次" +
                series.map((k) =>
                  "，" + names[k] + " " + m.sources[k].requests + " 次，失败 " + (m.sources[k].failed ?? 0) + " 次"
                ).join("")
              }
              className={
                "flex h-full min-w-0 flex-1 flex-col justify-end rounded-sm px-0.5 motion-safe:transition-opacity hover:bg-surface " +
                (pick && m.at !== at ? "opacity-75" : "")
              }
            >
              <span
                aria-hidden="true"
                className={
                  "flex w-full flex-col-reverse overflow-hidden rounded-t-sm motion-safe:transition-[height] motion-safe:duration-200 " +
                  (m.requests ? "" : "min-h-0.5 bg-outline")
                }
                style={{ height: (100 * m.requests) / max + "%" }}
              >
                {series.length ? (
                  series.map((k) => (
                    <span
                      key={k}
                      data-request-source={k}
                      className={"relative min-h-0 basis-0 " + sourceColors[k]}
                      style={{ flexGrow: m.sources[k].requests }}
                    >
                      {m.sources[k].failed > 0 && (
                        // Preserve a source-colored edge even if every request failed.
                        <span
                          data-request-failed=""
                          className={"absolute top-0 right-0 left-0.5 min-h-px max-h-full " + failurePattern}
                          style={{ height: (100 * m.sources[k].failed) / m.sources[k].requests + "%" }}
                        />
                      )}
                    </span>
                  ))
                ) : (
                  <>
                    <span className="bg-accent" style={{ flexGrow: m.succeeded }} />
                    <span className={failurePattern} style={{ flexGrow: m.failed }} />
                  </>
                )}
              </span>
            </button>
          );
        })}
      </div>
      <div className="mt-2 flex min-h-5 flex-wrap items-center justify-between gap-x-2 text-xs text-secondary tabular-nums">
        <span>{pick ? clock(pick.at).slice(0, 5) : "时段合计"}</span>
        <span className="ml-auto inline-flex items-center gap-1.5">
          {!split && <span className="size-2 rounded-sm bg-accent" />}
          成功 {number(selected.succeeded)}
        </span>
        <span className={"inline-flex items-center gap-1.5 " + (selected.failed ? failureText : "")}>
          <span aria-hidden="true" className={"size-2.5 rounded-xs " + failurePattern} />
          失败 {number(selected.failed)}
        </span>
      </div>
      {split && (
        <div
          role="group"
          aria-label="各来源请求数"
          className="mt-2 flex flex-wrap justify-between gap-x-2 gap-y-1 text-xs text-secondary"
        >
          {sources.map((k) => {
            const counts = selected.sources[k];
            return (
              <span key={k} className="grid grid-cols-[auto_1fr] items-center gap-x-1.5 gap-y-0.5">
                <span
                  aria-hidden="true"
                  data-request-source={k}
                  className={"size-2.5 rounded-xs " + sourceColors[k]}
                />
                <span className="whitespace-nowrap">
                  {names[k]} <b className="text-content">{number(counts?.requests)}</b>
                </span>
                <span className={"col-start-2 " + (counts?.failed ? failureText : "")}>
                  失败 {number(counts?.failed)}
                </span>
              </span>
            );
          })}
        </div>
      )}
    </div>
  );
}

const routeLabel = {
  profile: "账号资料",
  replies: "帖子和回复",
  statuses: "帖子列表",
  media: "媒体",
  articles: "文章",
  conversation: "会话",
  status: "单帖",
  thread: "讨论串",
};
function Report({ data, stale, children }) {
  const m = data.metrics;
  const { pool } = m.sources;
  const [source, setSource] = useViewState("crawl-source", null);
  const detail = m.sources[source];
  // Older cached dashboards do not have per-source minute buckets.
  const poolMinutes = m.trend?.length === m.windowMinutes && m.trend?.every((row) => row.sources)
    ? m.trend.filter((row) => row.sources.pool?.requests > 0).length
    : null;
  const visibleSources = Object.keys(names).filter((k) => {
    const counts = m.sources[k];
    const enabled = k === "official" || (k === "mirror" ? data.dualSource : data.poolEnabled);
    return counts && (enabled || counts.requests > 0);
  });
  return (
    <section aria-label="来源表现" className="text-sm tabular-nums">
      <div className="p-4">
        <div className="flex items-baseline justify-between">
          <h2 className="text-[19px] font-extrabold">来源表现</h2>
          <span className={"text-[13px] " + (stale ? amber : "text-secondary")}>
            {stale ? "更新中断" : "近 " + m.windowMinutes + " 分钟"}
          </span>
        </div>
        <div className="mt-3 flex items-baseline justify-between gap-2">
          <span>
            <b className="text-[22px] font-extrabold">
              <Value>{number(m.requests)}</Value>
            </b>{" "}
            次请求
          </span>
          <span className="text-[13px] text-secondary">
            成功率 <b className="text-content">{percent(m)}</b>
          </span>
        </div>
        <RequestHistory metrics={m} sources={visibleSources} />
        <table className="mt-4 w-full text-right text-[13px]">
          <thead className="text-secondary">
            <tr>
              {["来源", "成功 / 请求", "成功率", "限流"].map((title) => (
                <th
                  className="pb-2 font-normal first:text-left"
                  key={title}
                  scope="col"
                >
                  {title}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="divide-y divide-line border-y border-line">
            {visibleSources.map((k) => {
              const s = m.sources[k];
              return (
                <tr key={k}>
                  <th
                    className={
                      "text-left font-bold " +
                      (k === source ? "text-link" : "")
                    }
                    scope="row"
                  >
                    <button
                      type="button"
                      aria-expanded={source === k}
                      aria-label={names[k] + "请求详情"}
                      className="inline-flex min-h-10 items-center gap-0.5 hover:text-link"
                      onClick={() => setSource(source === k ? null : k)}
                    >
                      {names[k]}
                      {((k === "mirror" && data.dualSource === false) ||
                        (k === "pool" && data.poolEnabled === false)) && (
                        <span className="ml-1 text-xs font-normal text-secondary">
                          已停用
                        </span>
                      )}
                      <Icon
                        icon="lucide:chevron-down"
                        size={13}
                        className={
                          "text-secondary motion-safe:transition-transform " +
                          (source === k ? "rotate-180" : "")
                        }
                      />
                    </button>
                  </th>
                  <td>
                    {number(s.succeeded)}{" "}
                    <span className="text-secondary">
                      / {number(s.requests)}
                    </span>
                  </td>
                  <td className="font-semibold">
                    <Value>{percent(s)}</Value>
                  </td>
                  <td className={s.limited ? amber : "text-secondary"}>
                    {s.limited}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
        {detail && (
          <div
            className="border-b border-line py-2.5 text-[13px] leading-5 text-secondary"
            role="region"
            aria-label={names[source] + "最近请求"}
          >
            <p>
              <b className="text-content">{names[source]}</b>　失败{" "}
              {number(detail.failed)} 次，其中限流或要求等待{" "}
              {number(detail.limited)} 次。
              {detail.poolWaits > 0 && (
                <>另有号池繁忙（503）{number(detail.poolWaits)} 次，任务会稍后重试或由其他来源接手。</>
              )}
            </p>
            {detail.lastAt ? (
              <p>
                {clock(detail.lastAt)} ·{" "}
                {routeLabel[detail.lastRoute] ?? "最近请求"} ·{" "}
                <span className={detail.lastOk ? "text-content" : amber}>
                  {detail.lastOk ? "成功" : "失败"}
                  {detail.lastStatus ? "（" + detail.lastStatus + "）" : ""}
                </span>
              </p>
            ) : (
              <p>此时段暂无请求明细。</p>
            )}
          </div>
        )}
        {data.poolEnabled && pool && (
          <div className="pt-3">
            <div className="flex flex-wrap items-center justify-between gap-1">
              <span className="font-bold">小号池列表</span>
              <span className="text-[13px] text-secondary">
                {pool.lastAt
                  ? "最近请求 " + clock(pool.lastAt)
                  : "窗口内还没有请求"}
              </span>
            </div>
            <p className="mt-1">
              已处理{" "}
              <b>
                <Value>{number(pool.savedPages)}</Value> 页
              </b>
              ，新增{" "}
              <b>
                <Value>{number(pool.added)}</Value> 条帖子
              </b>
            </p>
            {pool.poolWaits > 0 && (
              <p className="mt-1 text-[13px] leading-5 text-secondary">
                {number(pool.failed)} 次失败中有 {number(pool.poolWaits)} 次是号池繁忙，已计入请求失败率。
              </p>
            )}
            {poolMinutes != null && (
              <p className="mt-1 text-[13px] leading-5 text-secondary">
                {m.windowMinutes} 分钟里有 {poolMinutes} 分钟收到小号池的请求结果。成功率只统计已返回的请求。
              </p>
            )}
            {pool.measuredPages > 0 ? (
              <p className="mt-1 text-[13px] leading-5 text-secondary">
                {pool.measuredPages < pool.savedPages && (
                  <span className="block">
                    其中 {number(pool.measuredPages)} 页有判重明细
                  </span>
                )}
                已有 {number(pool.duplicates)} 条次 · 排除{" "}
                {number(pool.excluded)} 条次 ·{" "}
                <span className="whitespace-nowrap">
                  空页 {number(pool.emptyPages)}
                </span>
              </p>
            ) : (
              pool.savedPages > 0 &&
              !pool.added && (
                <p className="mt-1 text-[13px] leading-5 text-secondary">
                  已读取列表，本时段未发现可新增的帖子。
                </p>
              )
            )}
          </div>
        )}
      </div>
      <div className="border-t border-line p-4">
        <div className="flex items-baseline justify-between">
          <h3 className="text-[15px] font-bold">任务流转</h3>
          <span className="text-[13px] text-secondary">
            {stale ? "截至 " + clock(m.asOf) : "近 " + m.windowMinutes + " 分钟"}
          </span>
        </div>
        <div className="mt-2 flex flex-wrap gap-x-5 gap-y-1">
          <span>
            新入队{" "}
            <b>
              <Value>{number(m.created)}</Value>
            </b>
          </span>
          <span>
            已完成{" "}
            <b>
              <Value>{number(m.completed)}</Value>
            </b>
          </span>
        </div>
        {m.createdBy && (
          <div
            role="group"
            aria-label="新入队来源"
            className="mt-2 grid grid-cols-2 gap-x-5 gap-y-1 border-y border-line py-2 text-[13px] text-secondary"
          >
            {Object.entries(incomingLabels).map(([key, label]) => (
              <span
                key={key}
                className="flex items-baseline justify-between gap-1"
              >
                {label}{" "}
                <b className="text-content">
                  <Value>{number(m.createdBy[key])}</Value>
                </b>
              </span>
            ))}
          </div>
        )}
        <p className="mt-2 text-[13px] leading-5 text-secondary">
          {data.syncSeconds > 0 && (
            <>账号同步含首次抓取，常规间隔 {syncInterval(data.syncSeconds)}。</>
          )}
          {m.replyQueueLimit === 0 ? (
            <>回复补查已关闭。</>
          ) : m.replyQueueLimit > 0 ? (
            <>
              新的回复任务按空位排入，补位上限 {number(m.replyQueueLimit)}{" "}
              项（含执行中）。
            </>
          ) : null}
          翻页、换源和重试沿用原任务，不计入新入队。
        </p>
        <details className="group/metric mt-1 text-[13px] leading-5 text-secondary">
          <summary className="flex min-h-9 w-fit list-none items-center gap-1 text-link">
            统计说明{" "}
            <Icon
              icon="lucide:chevron-down"
              size={14}
              className="motion-safe:transition-transform group-open/metric:rotate-180"
            />
          </summary>
          <p>
            官方直连 FxEmbed 公共 API。自建指匿名镜像，小号池使用独立的
            Worker。已停用来源的历史请求仍计入所选时段。限流协调请求另计，不包含在此表。
          </p>
          <p className="mt-1">
            按分钟统计归档站已返回结果的公开请求。一次请求可能触发多次上游读取，限流失败计入失败次数。成功请求也可能用完剩余额度，等待期间没有发出的请求不计入成功率。成功返回不代表有新帖。新增只计小号池在列表中首次保存的帖子，含本人回复。
          </p>
          <p className="mt-1">
            新入队按创建时间统计。账号列表有缺口时，系统可另建历史补抓任务。单帖提交、用帖子定位账号和未标明来源的任务归入“手动或其他”。待补齐任务不计入已完成。仅回复数量有差异的已存原帖可正常完成。
          </p>
          <p className="mt-1">
            统计截至 {clock(m.asOf)}
            ，批量写入会延迟几秒。不含个人主号、媒体下载和离线包。已完成按当前任务状态估算，重新入队后可能减少。
          </p>
          <p className="mt-1">
            判重按每页本人帖子计算。同一帖跨页出现会重复计次。空页指没有本人帖子的列表页。
          </p>
        </details>
      </div>
      {children && <div className="border-t border-line">{children}</div>}
    </section>
  );
}

export function QueuePerformance({ data, stale, children }) {
  const [panel, setPanel] = useState(null);
  const [open, setOpen] = useViewState("crawl-performance", false);
  useEffect(() => {
    const media = window.matchMedia("(min-width: 1070px)");
    const align = () =>
      setPanel(
        media.matches ? document.getElementById("crawl-performance") : null,
      );
    align();
    media.addEventListener("change", align);
    return () => media.removeEventListener("change", align);
  }, []);
  if (!data?.metrics) return children;
  const report = (
    <Report data={data} stale={stale}>
      {children}
    </Report>
  );
  if (panel) return createPortal(report, panel);
  const { pool } = data.metrics.sources;
  return (
    <div className="border-b border-line min-[1070px]:hidden">
      <button
        type="button"
        className="flex min-h-11 w-full items-center gap-2 px-4 text-left text-[13px] hover:bg-hover"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-label={open ? "收起来源表现" : "查看来源表现"}
      >
        <Icon
          icon="lucide:chart-no-axes-column"
          size={16}
          className="shrink-0 text-link"
        />
        <span className="flex min-w-0 flex-1 flex-wrap gap-x-1.5 py-1.5 tabular-nums">
          <b className="max-[420px]:w-full">
            {stale ? "更新中断" : "近 " + data.metrics.windowMinutes + " 分钟"}
            {data.poolEnabled && pool?.requests > 0 && " · 小号池"}
          </b>
          {data.poolEnabled && pool?.requests ? (
            <span className="flex flex-wrap gap-x-1">
              <span>成功 {percent(pool)}</span>
              <span>· {number(pool.savedPages)} 页</span>
              <span>· 新增 {number(pool.added)} 条</span>
              {pool.poolWaits > 0 && <span>· 繁忙 {number(pool.poolWaits)} 次</span>}
            </span>
          ) : (
            <span>
              新入队 {data.metrics.created} · 已完成 {data.metrics.completed}
            </span>
          )}
        </span>
        <Icon
          icon="lucide:chevron-down"
          size={16}
          className={
            "shrink-0 text-secondary motion-safe:transition-transform " +
            (open ? "rotate-180" : "")
          }
        />
      </button>
      {open && report}
    </div>
  );
}
