"use client";

import Link from "next/link";
import { useState } from "react";
import { anchorRequest, canVerifyAuthor } from "./crawl-anchor.mjs";
import { dateLabel } from "./client";
import Icon from "./Icon";
import { button, field, primary, textButton } from "./styles";

const states = {
  ready: "排队中",
  leased: "抓取中",
  paused: "已暂停",
  dead_letter: "重试已用尽",
  succeeded: "已完成",
  waiting: "等待同步",
  syncing: "同步中",
  disabled: "已暂停",
  endpoint_exhausted: "已读至来源末尾",
  recent_scan: "已衔接上次同步",
  media_only:
    "账号时间线不可用，本次仅从媒体列表补抓，纯文字帖和回复可能缺失。",
  posts_only: "已读取普通帖子列表，带回复的时间线不可用，可能缺少本人回复。",
  page_budget: "已达本轮页数上限，继续时会从断点读取。",
  repeated_cursor: "来源重复返回相同页面，已停止翻页。",
  unparsed_records: "部分记录无法解析，已保留可读取的内容。",
  invalid_cursor: "来源的分页游标已失效。",
  lease_expired: "任务超时，请重试。",
  provider_fallback: "已切换到备用来源。",
  http_401: "来源需要身份验证。",
  http_402: "来源要求付费。",
  http_403: "来源拒绝访问。",
  http_404: "来源未返回目标内容。",
  http_410: "来源已不再提供此内容。",
  http_429: "来源限流，重试仍会等待冷却结束。",
  SourceError: "无法确认来源数据，请稍后重试或检查来源配置。",
  ValueError: "来源数据无法解析，请检查内容格式。",
  URLError: "无法连接来源，请检查网络。",
  TimeoutError: "连接来源超时。",
  ConnectionError: "无法连接来源。",
  NewConnectionError: "无法连接来源，请检查网络。",
  NameResolutionError: "无法解析来源地址，请检查网络。",
  ConnectTimeoutError: "连接来源超时。",
  ReadTimeoutError: "等待来源响应超时。",
};
const replyStates = {
  partial: "只获取到部分评论",
  status_only: "仅获取到单帖，未获取评论列表",
  unavailable: "来源未提供评论列表",
  endpoint_exhausted: "已读至评论列表末尾",
};
const endpoints = {
  "fxembed-v2-conversation": "FxEmbed · 会话 v2",
  "fxembed-v2-status": "FxEmbed · 单帖 v2",
  "fxembed-v1-status": "FxEmbed · 单帖 v1",
  "fxembed-v2-profile-replies": "FxEmbed · 账号帖子和回复",
  "fxembed-v2-profile-statuses": "FxEmbed · 账号帖子",
  "fxembed-v2-profile-media": "FxEmbed · 媒体列表",
};
export const providerName = (p) =>
  ({ fxembed: "FxEmbed", twitterapi: "TwitterAPI.io" })[p] || p || "未知来源";

function errorText(error) {
  if (/^http_\d{3}$/.test(error))
    return (
      "HTTP " + error.slice(5) + " · " + (states[error] || "来源请求失败。")
    );
  return states[error] || error;
}

function Replies({ job }) {
  if (!job.replyState && job.replyCount == null) return null;
  return (
    <>
      {job.replyCount != null && (
        <p className="mt-1 text-sm text-content">
          已保存 {job.replyCount} 条评论
          {job.directReplyCount != null && (
            <>，其中直接回复 {job.directReplyCount} 条</>
          )}
        </p>
      )}
      <p>
        {[
          job.reportedReplies != null
            ? "来源显示 " + job.reportedReplies + " 条回复"
            : null,
          replyStates[job.replyState],
        ]
          .filter(Boolean)
          .join(" · ")}
      </p>
    </>
  );
}

function VerifyAuthor({ handle, busy, act }) {
  const [error, setError] = useState("");
  async function submit(event) {
    event.preventDefault();
    if (busy) return;
    setError("");
    try {
      const body = anchorRequest(handle, event.currentTarget.elements.post.value);
      await act(
        "/crawl",
        "已重新排队，将先核对帖子作者是否为 @" + handle + "。",
        body,
        setError,
      );
    } catch (e) {
      setError(e.message);
    }
  }
  return (
    <details className="mt-1">
      <summary className="w-fit py-2 text-sm text-link hover:underline">
        用公开帖子确认作者
      </summary>
      <form onSubmit={submit} className="pb-2">
        <label>
          @{handle} 的公开帖子链接
          <input
            name="post"
            type="url"
            className={field}
            placeholder={"https://x.com/" + handle + "/status/…"}
            autoComplete="off"
            spellCheck={false}
            autoCapitalize="none"
            required
            maxLength={2048}
            disabled={busy}
            aria-invalid={!!error}
            onChange={() => setError("")}
          />
        </label>
        {error && (
          <p role="alert" className="mt-1 text-danger">
            {error}
          </p>
        )}
        <p className="mt-1">
          仅向 FxEmbed 提交账号和帖子 ID。确认作者后会重试时间线，必要时改查媒体列表。
        </p>
        <div className="mt-2 flex justify-end">
          <button type="submit" disabled={busy} className={primary}>
            验证并归档
          </button>
        </div>
      </form>
    </details>
  );
}

function JobDetails({ job }) {
  return (
    <details className="mt-1 text-[13px] text-secondary">
      <summary className="w-fit py-1 hover:text-link">任务详情</summary>
      <div className="space-y-0.5 border-l-2 border-line pl-3">
        <p>
          任务 #{job.id} · 本页已尝试 {job.attempts} / {job.maxAttempts} 次
        </p>
        {job.requestedFrom && job.requestedUntil && (
          <p>
            请求日期（UTC）{job.requestedFrom.slice(0, 10)} 至{" "}
            {job.requestedUntil.slice(0, 10)} 前
          </p>
        )}
        {job.observedFrom && job.observedUntil && (
          <p>
            已观察帖子（UTC）{job.observedFrom.slice(0, 19).replace("T", " ")}{" "}
            至 {job.observedUntil.slice(0, 19).replace("T", " ")}
          </p>
        )}
        {job.endpoint && <p>接口 {job.endpoint}</p>}
        {job.error && job.error !== "manual_pause" && (
          <p>上次状态码 {job.error}</p>
        )}
        <p>更新于 {dateLabel(job.updatedAt, true)}</p>
      </div>
    </details>
  );
}

const row =
  "flex gap-3 border-b border-line px-4 py-3 text-[13px] leading-5 wrap-anywhere text-secondary hover:bg-hover";
const glyph =
  "grid size-10 shrink-0 place-items-center rounded-full bg-surface text-content";
const title = "text-[15px] font-bold text-content";

export function JobRow({ job, busy, act }) {
  const active = ["ready", "leased"].includes(job.state);
  const partial =
    ["media_only", "posts_only"].includes(job.progress) ||
    ["partial", "status_only"].includes(job.replyState);
  const manual = job.error === "manual_pause";
  const canContinue = job.error === "page_budget";
  const label = active
    ? "暂停"
    : manual
      ? "恢复"
      : canContinue
        ? "继续"
        : "重试";
  const name = job.mode === "status" ? "帖子 " + job.target : "@" + job.target;
  const icon = {
    status: "lucide:messages-square",
    timeline: "lucide:user-round",
    window: "lucide:calendar-range",
  }[job.mode];
  return (
    <li className={row}>
      <span className={glyph}>
        <Icon icon={icon} size={21} />
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex items-start justify-between gap-2">
          {job.saved && job.mode === "status" ? (
            <Link
              className={title + " hover:underline"}
              href={"/posts/" + encodeURIComponent(job.target)}
            >
              {name}
            </Link>
          ) : (
            <span className={title}>{name}</span>
          )}
          <span
            className={
              "shrink-0 font-medium " +
              (active ? "text-link" : "text-secondary")
            }
          >
            {job.state === "succeeded" && partial
              ? "部分完成"
              : states[job.state] || job.state}
          </span>
        </div>
        <p>
          {endpoints[job.endpoint] || providerName(job.provider)}
          {job.mode === "window"
            ? " · 历史搜索"
            : job.mode === "timeline" && !endpoints[job.endpoint]
              ? " · 账号时间线"
              : ""}{" "}
          · 已读 {job.pages} 页
        </p>
        {job.mode === "status" && <Replies job={job} />}
        {job.mode === "timeline" && job.archivedPosts != null && (
          <p>
            本站已存 {job.archivedPosts} 条
            {job.reportedStatuses != null && <> · 抓取时主页显示 {job.reportedStatuses} 条</>}
            {job.reportedMedia != null && <> · 媒体帖 {job.reportedMedia} 条</>}
          </p>
        )}
        {job.state === "succeeded" &&
          !job.replyState &&
          states[job.progress] && <p>{states[job.progress]}</p>}
        {job.error && !manual && (
          <p
            className={
              "mt-1 " +
              (canContinue || active ? "text-secondary" : "text-danger")
            }
          >
            {errorText(job.error)}
          </p>
        )}
        {canVerifyAuthor(job) && (
          <VerifyAuthor handle={job.target} busy={busy} act={act} />
        )}
        {(job.state === "ready" || job.error === "http_429") &&
          Date.parse(job.runAfter) > Date.now() && (
            <p>最早执行时间 {dateLabel(job.runAfter, true)}</p>
          )}
        <div className="mt-1 flex items-start justify-between gap-2">
          <JobDetails job={job} />
          {job.state !== "succeeded" && (
            <button
              className={button + " shrink-0"}
              disabled={busy}
              onClick={() =>
                act(
                  "/jobs/" + job.id + (active ? "/pause" : "/retry"),
                  active ? "任务已暂停。" : "任务已重新排队。",
                )
              }
            >
              {label}
            </button>
          )}
        </div>
      </div>
    </li>
  );
}

export function TargetRow({ target, busy, act, onFailures }) {
  const prefix = "/targets/" + encodeURIComponent(target.handle) + "/";
  const disabled = target.state === "disabled";
  const failed = ["paused", "dead_letter"].includes(target.state);
  return (
    <li className={row}>
      <span className={glyph}>
        <Icon icon="lucide:user-round" size={21} />
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex items-center justify-between gap-2">
          <span className={title}>@{target.handle}</span>
          <span>{states[target.state] || target.state}</span>
        </div>
        <p>
          {providerName(target.source)} ·{" "}
          {target.lastSuccess
            ? "上次同步 " + dateLabel(target.lastSuccess, true)
            : "尚无同步记录"}
        </p>
        {["waiting", "ready"].includes(target.state) && target.nextSync && (
          <p>下次同步 {dateLabel(target.nextSync, true)}</p>
        )}
        <div className="mt-2 flex flex-wrap items-center justify-end gap-4">
          {failed ? (
            <button className={textButton} onClick={onFailures}>
              查看待处理任务
            </button>
          ) : (
            <>
              {target.state === "waiting" && (
                <button
                  className={textButton}
                  disabled={busy}
                  onClick={() => act(prefix + "sync", "已安排立即同步。")}
                >
                  立即同步
                </button>
              )}
              <button
                className={button}
                disabled={busy}
                onClick={() =>
                  act(
                    prefix + (disabled ? "resume" : "pause"),
                    disabled ? "已恢复定时同步。" : "已暂停定时同步。",
                  )
                }
              >
                {disabled ? "恢复同步" : "暂停同步"}
              </button>
            </>
          )}
        </div>
      </div>
    </li>
  );
}
