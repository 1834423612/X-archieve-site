"use client";

import { useEffect, useState } from "react";
import Icon from "./Icon";

const routeNames = { statuses: "帖子", replies: "帖子和回复", media: "媒体" };

function timeLabel(iso, now) {
  const d = new Date(iso);
  const date = new Date(now);
  const clock = d.toLocaleTimeString("zh-CN", { hour12: false });
  if (d.toDateString() === date.toDateString()) return clock;
  return (
    (date.getFullYear() === d.getFullYear() ? "" : d.getFullYear() + "/") +
    (d.getMonth() + 1) +
    "/" +
    d.getDate() +
    " " +
    clock
  );
}

function Deadline({ until, relative = false }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!relative) return;
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [relative]);
  const seconds = Math.ceil((Date.parse(until) - now) / 1000);
  const showWait = relative && seconds > 0 && seconds < 3600;
  const wait =
    seconds < 60
      ? seconds + " 秒后"
      : "约 " + Math.ceil(seconds / 60) + " 分钟后";
  return (
    <time
      className="whitespace-nowrap tabular-nums"
      dateTime={until}
      title={new Date(until).toLocaleString("zh-CN", { hour12: false })}
    >
      {showWait ? wait : timeLabel(until, now)}
    </time>
  );
}

export function Cooldowns({ until, routes }) {
  if (until)
    return (
      <div
        role="status"
        className="flex items-start gap-3 border-b border-line bg-amber-500/[0.07] px-4 py-3 text-[13px] leading-5"
      >
        <Icon
          icon="lucide:pause-circle"
          size={18}
          className="mt-0.5 shrink-0 text-amber-700 [[data-theme=dark]_&]:text-amber-400"
        />
        <div>
          <p className="flex flex-wrap gap-x-2">
            <strong className="text-sm">全局限流等待</strong>
            <span>
              最早 <Deadline until={until} /> 自动探测
            </span>
          </p>
          <p className="mt-1 text-secondary">
            官方和自建来源都已暂停。系统确认恢复后会继续队列，无需手动重试。已存内容仍可阅读。
          </p>
        </div>
      </div>
    );
  const active = (routes ?? [])
    .filter((r) => Date.parse(r.until) > Date.now())
    .sort((a, b) => Date.parse(a.until) - Date.parse(b.until));
  if (!active.length) return null;
  const next = active[0].until;
  return (
    <details className="group/cooling border-b border-line text-[13px] leading-5 text-secondary">
      <summary className="flex min-h-12 cursor-pointer list-none items-center gap-2.5 px-4 py-2 hover:bg-hover">
        <Icon
          icon="lucide:timer"
          size={17}
          className="shrink-0 text-amber-700 [[data-theme=dark]_&]:text-amber-400"
        />
        <span className="min-w-0 flex-1">
          <b className="font-semibold text-content">
            {active.length} 个接口冷却中
          </b>
          <span className="hidden sm:inline"> · 其他接口正常调度</span>
          <span className="block sm:hidden">仅影响以下请求</span>
        </span>
        <span className="text-right">
          最早检查{" "}
          <span className="block text-content sm:inline">
            <Deadline until={next} relative />
          </span>
        </span>
        <Icon
          icon="lucide:chevron-down"
          size={16}
          className="shrink-0 motion-safe:transition-transform group-open/cooling:rotate-180"
        />
      </summary>
      <div className="px-4 pb-3">
        <p>
          以下请求连续失败，系统会按表中时间自动检查。等待不消耗重试次数，其他接口继续工作，已存内容不变。
        </p>
        <dl className="mt-2 divide-y divide-line">
          {active.map(({ source, route, pagination, until }) => (
            <div
              key={[source, route, pagination].join("-")}
              className="flex flex-wrap items-baseline justify-between gap-x-3 py-2"
            >
              <dt className="font-medium text-content">
                {source === "mirror" ? "自建" : "官方"} ·{" "}
                {routeNames[route] ?? "时间线"} · {pagination ? "翻页" : "首页"}
              </dt>
              <dd>
                <Deadline until={until} />
              </dd>
            </div>
          ))}
        </dl>
        <p>任务还要按队列顺序执行，具体时间见每条任务。</p>
      </div>
    </details>
  );
}

function QueueNote({ activity, until, retrying }) {
  const {
    running,
    queued,
    retrying: retryCount,
    nextQueuedAt,
    nextRetryAt,
  } = activity;
  if (until) return <>等待来源恢复，系统会保留当前进度。</>;
  if (retrying && !retryCount) return null;
  if (retrying || (retryCount && !queued && !running)) {
    return (
      <>
        {Date.parse(nextRetryAt) > Date.now() ? (
          <>
            最早 <Deadline until={nextRetryAt} /> 自动重试。
          </>
        ) : (
          "已到重试时间，正等待空闲位置。"
        )}
        无需手动重试。
      </>
    );
  }
  if (!running && queued + retryCount > 0) {
    const next = [nextQueuedAt, nextRetryAt]
      .filter(Boolean)
      .sort((a, b) => Date.parse(a) - Date.parse(b))[0];
    if (Date.parse(next) > Date.now())
      return (
        <>
          任务按计划等待，最早 <Deadline until={next} /> 继续。
        </>
      );
    return <>任务正在排队，轮到后会自动开始。</>;
  }
  if (retryCount) return <>上次未成功的任务会稍后自动重试，不影响当前抓取。</>;
  if (running) return <>抓取完成后，图片和视频会进入下载队列。</>;
  return <>当前没有进行中的公开抓取。</>;
}

export function QueueActivity({ data, retrying, toggle, until }) {
  const a = data.activity;
  if (!a)
    return retrying || data.retryCount > 0 ? (
      <button
        type="button"
        aria-pressed={retrying}
        onClick={toggle}
        className="flex min-h-11 w-full items-center gap-2 border-b border-line px-4 text-sm text-link hover:bg-hover"
      >
        <Icon icon="lucide:clock" size={16} />
        自动重试 {data.retryCount} 项
        <span className="ml-auto">{retrying ? "显示全部" : "只看重试"}</span>
      </button>
    ) : null;
  const metric =
    "flex min-w-0 items-center justify-center gap-x-1.5 text-[13px] text-secondary sm:text-sm";
  const count = "text-[17px] font-bold leading-6 tabular-nums";
  const usable = a.retrying > 0 || retrying;
  return (
    <div
      className="border-b border-line px-2 pb-2.5 pt-1 sm:px-3"
      role="group"
      aria-label="公开抓取进度"
    >
      <div className="grid grid-cols-[1fr_1fr_1.3fr] items-center sm:grid-cols-3">
        <div className={metric + " border-r border-line"}>
          <b className={count + (a.running ? " text-link" : " text-content")}>
            {a.running}
          </b>{" "}
          抓取中
        </div>
        <div className={metric + " border-r border-line"}>
          <b className={count + " text-content"}>{a.queued}</b> 排队中
        </div>
        <button
          type="button"
          className={
            metric +
            " min-h-11 rounded-full enabled:hover:bg-hover aria-pressed:bg-accent/10 enabled:text-link"
          }
          aria-label={
            "自动重试 " +
            a.retrying +
            " 项，" +
            (retrying ? "显示全部" : "仅看等待重试的任务")
          }
          aria-pressed={retrying}
          disabled={!usable}
          onClick={toggle}
        >
          <b className={count}>{a.retrying}</b> 等待重试
          {usable && (
            <Icon
              icon={retrying ? "lucide:x" : "lucide:chevron-right"}
              size={15}
              className="shrink-0"
            />
          )}
        </button>
      </div>
      <p className="px-2 text-center text-[13px] leading-5 text-secondary">
        <QueueNote activity={a} until={until} retrying={retrying} />
      </p>
    </div>
  );
}
