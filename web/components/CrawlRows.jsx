"use client";

import Link from "next/link";
import { CaptureSettings } from "./CapturePlan";
import { useEffect, useRef, useState } from "react";
import { anchorRequest, canVerifyAuthor } from "./crawl-anchor.mjs";
import { dateLabel } from "./client";
import { publicSeries, sourceName } from "./queue-sources.mjs";
import Icon from "./Icon";
import { AuthorIdentity } from "./Shared";
import { button, field, iconButton, primary, textButton } from "./styles";

const states = {
  ready: "排队中",
  continue: "等待续抓",
  scheduled: "等待调度",
  retry: "等待重试",
  checking: "换源核实",
  source_check: "正在向其他公开来源核实。",
  sources_missing: "多个公开来源都未找到该账号，已停止重试。请核对用户名。",
  source_unconfirmed: "不同来源的结果不一致，稍后自动复查。",
  sources_forbidden: "多个公开来源均返回 403，暂时无法确认访问权限。",
  issuer_retry: "该页只能由原来源续读，已保留断点。",
  pool_restricted: "号池返回的内容受限，未保存受限数据。",
  profile_restricted: "来源限制了此账号的访问，本站保留已存内容。",
  cooling: "接口冷却中",
  limited: "全局限流",
  rate: "来源限流",
  leased: "抓取中",
  manual: "手动暂停",
  paused: "待处理",
  checkpoint: "待继续",
  dead_letter: "重试已用尽",
  succeeded: "已完成",
  waiting: "等待同步",
  once: "单次同步",
  syncing: "已安排同步",
  disabled: "已暂停",
  suspended: "原站已停用",
  endpoint_exhausted: "已读至来源末尾",
  recent_scan: "已衔接上次同步",
  media_only: "媒体已单独补抓，纯文字帖和回复可能缺失。后续同步会再查时间线。",
  posts_only: "已读取普通帖子列表，带回复的时间线不可用，可能缺少本人回复。",
  page_budget: "已达本轮页数上限，继续时会从断点读取。",
  repeated_cursor: "来源重复了分页位置，已保留上次有效断点。",
  repeated_page: "来源再次返回同一批帖子，已去重并保留断点。",
  partial_scan: "已保留断点，普通帖子和媒体分开补抓。",
  unparsed_records: "部分记录无法解析，已保留可读取的内容。",
  invalid_cursor: "来源的分页游标已失效。",
  lease_expired: "上次抓取超时。",
  provider_fallback: "已切换到备用来源。",
  http_401: "来源需要身份验证。",
  http_402: "来源要求付费。",
  http_403: "来源拒绝访问。",
  http_408: "来源接收请求超时。",
  http_404: "来源未返回目标内容。",
  http_410: "来源已不再提供此内容。",
  http_429: "上次请求触发了来源限流。",
  http_500: "来源暂时无法返回这一页。",
  http_502: "来源网关未返回有效数据。",
  http_503: "来源服务暂时不可用。",
  http_504: "来源网关等待超时。",
  SourceError: "旧任务未记录具体原因，重试后将重新核验来源与作者。",
  profile_mismatch: "资料中的账号和提交的账号不一致，请核对用户名。",
  profile_suspended: "来源报告账号停用。本站未独立核实，已保留现有归档。",
  profile_suspected: "账号疑似停用，尚未核实。已保留现有归档，可单独重新查询。",
  profile_unconfirmed: "公开来源暂时无法确认账号状态，不代表账号已停用。",
  post_deleted: "来源显示原帖已删除，本站保留已存内容。",
  post_suspended: "来源报告原作者账号停用。本站未独立核实，已保留现有归档。",
  post_unavailable: "原帖暂时不可用，本站仍保留备份。",
  post_restricted: "来源限制了此帖的访问，本站保留已存内容。",
  profile_protected: "此账号已设置保护，公开来源无法读取。",
  profile_login_required: "查看此账号需要登录。",
  post_login_required: "查看此帖需要登录。",
  post_protected: "原帖受保护，公开来源无法读取。",
  anchor_mismatch: "帖子作者与账号不匹配，请使用该账号本人发布的原帖。",
  timeline_owner_mismatch: "时间线未能确认本人发布的内容，已跳过无关帖子。",
  status_unavailable: "来源未返回所请求的帖子。请确认原帖仍然可见。",
  invalid_response: "来源返回的数据不完整，已保留上次有效记录。",
  missing_replies: "来源未提供这页评论，已保存的帖子仍可查看。",
  checkpoint_scope_changed:
    "账号状态或公开访问权限已变化，已停止补抓并保留断点。",
  reply_scope_changed:
    "账号已暂停、权限已变化或原帖不再允许补抓，评论任务已停止。",
  profile_origin_invalid: "账号资料的备用来源配置有误。",
  source_unavailable: "来源暂时没有提供可用数据。",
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
  "fxembed-v2-thread": "FxEmbed · 同作者串帖",
  "fxembed-v2-profile-articles": "FxEmbed · 文章列表",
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
      (states[error] || "来源请求失败。").replace(/。$/, "") +
      "（HTTP " +
      error.slice(5) +
      "）"
    );
  return Object.hasOwn(states, error)
    ? states[error]
    : "上次抓取未完成，错误代码见任务详情。";
}

const clock = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});

function localTime(value) {
  const date = new Date(value);
  const today = date.toDateString() === new Date().toDateString();
  return (today ? "" : dateLabel(value) + " ") + clock.format(date);
}

function RunTime({ value }) {
  return (
    <time
      dateTime={value}
      title={dateLabel(value, true)}
      className="inline-block tabular-nums"
    >
      {localTime(value)}
    </time>
  );
}

function latest(now, ...times) {
  return times.reduce(
    (next, value) =>
      Date.parse(value) > (next ? Date.parse(next) : now) ? value : next,
    null,
  );
}

function jobStatus(job, providerUntil, now) {
  if (job.state === "paused" && job.error === "manual_pause") return "manual";
  if (job.state === "paused" && job.error === "page_budget")
    return "checkpoint";
  if (job.state !== "ready") return job.state;
  if (job.queueStage === "checking") return "checking";
  if (job.provider === "fxembed" && Date.parse(providerUntil) > now)
    return "limited";
  if (Date.parse(job.routeCoolingUntil) > now) return "cooling";
  if (job.error === "http_429" && Date.parse(job.runAfter) > now) return "rate";
  if (job.queueStage === "cooling") return "cooling";
  if (job.autoRetry || job.queueStage === "retry") return "retry";
  if (job.queueStage === "continue" || (job.hasProgress && job.error === "page_budget"))
    return "continue";
  if (job.queueStage === "scheduled" && Date.parse(job.runAfter) > now)
    return "scheduled";
  return "ready";
}

function MirrorResult({ mirror, requestSource = "official" }) {
  if (!mirror) return null;
  const next = requestSource === "official"
    ? "交由官方来源"
    : requestSource && requestSource !== "mirror"
      ? `由${sourceName(requestSource)} 接手`
      : "待其他来源";
  const label = {
    profile: "已读取账号资料",
    supplement:
      mirror.added > 0
        ? "核对时间线，新增 " + mirror.added + " 条主帖"
        : "已核对时间线，没有新增主帖",
    handoff: "已接手单帖",
    unconfirmed: `账号状态未核实，${next}核对`,
    unavailable: `未取得有效结果，${next}处理`,
    limited: "上次请求受限",
  }[mirror.state];
  if (!label) return null;
  return (
    <p className="flex items-start gap-1.5">
      <Icon icon="lucide:git-merge" size={14} className="mt-0.5 shrink-0" />
      <span>上次自建来源 · {label}</span>
    </p>
  );
}

function visibleOnly(job) {
  return (
    job.mode === "status" &&
    job.state === "succeeded" &&
    job.replyState === "visible_only" &&
    !job.needsCoverage
  );
}

function Replies({ job }) {
  if (!job.replyState && job.replyCount == null) return null;
  // The source count covers direct replies. replyCount also includes nested ones.
  const visible = visibleOnly(job);
  const difference =
    visible &&
    Number.isSafeInteger(job.reportedReplies) &&
    Number.isSafeInteger(job.directReplyCount)
      ? Math.abs(job.reportedReplies - job.directReplyCount)
      : 0;
  const counts = [
    job.directReplyCount != null ? "直接回复 " + job.directReplyCount + " 条" : null,
    job.reportedReplies != null ? "来源显示 " + job.reportedReplies + " 条回复" : null,
    difference ? "相差 " + difference + " 条" : null,
    replyStates[job.replyState],
  ].filter(Boolean);
  return (
    <>
      {counts.length > 0 && <p>{counts.join(" · ")}</p>}
      {visible && (
        <p>
          {difference > 0 && "回复数量差异仅作记录，不会因此重新排队。"}
          可在帖子菜单选择「更新归档快照」。
        </p>
      )}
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
      const body = anchorRequest(
        handle,
        event.currentTarget.elements.post.value,
      );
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
          请使用该账号本人发布的原帖。仅向 FxEmbed 提交账号和帖子
          ID，确认作者后重试时间线，必要时改查媒体列表。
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

const routes = {
  statuses: "帖子",
  replies: "帖子和本人回复",
  media: "媒体帖",
  articles: "文章",
  profile: "账号资料",
  status: "单帖",
  conversation: "会话",
};

function RequestStats({ stats }) {
  if (!stats?.requests) return null;
  const sources = publicSeries(stats.sources).filter(
    (key) => stats.sources?.[key]?.requests,
  );
  const last = [
    Number.isFinite(Date.parse(stats.lastAt)) && localTime(stats.lastAt),
    sources.includes(stats.lastSource) && sourceName(stats.lastSource),
    routes[stats.lastRoute],
    /^\d{3}$/.test(stats.lastStatus) && "HTTP " + stats.lastStatus,
    stats.lastOk != null && (stats.lastOk ? "成功" : "未成功"),
  ].filter(Boolean);
  return (
    <div className="tabular-nums">
      <p>
        请求 {stats.requests} 次 · 成功 {stats.succeeded} · 失败 {stats.failed}{" "}
        · 限流 {stats.limited}
      </p>
      <p>
        {sources
          .map(
            (key) =>
              sourceName(key) + " " + stats.sources[key].requests + " 次",
          )
          .join(" · ")}
      </p>
      {last.length > 0 && <p>最近请求 · {last.join(" · ")}</p>}
    </div>
  );
}

function JobDetails({ job, status, providerUntil, tracking, children }) {
  return (
    <div className="mt-1 grid grid-cols-[1fr_auto] items-start gap-x-2">
      <details className="group/job col-span-full row-start-1">
        <summary className="flex min-h-11 w-fit items-center gap-1 text-[13px] hover:text-link">
          任务详情
          <Icon
            icon="lucide:chevron-down"
            size={15}
            className="motion-safe:transition-transform group-open/job:rotate-180"
          />
        </summary>
        <div className="space-y-1 border-t border-line py-2 tabular-nums">
          <p className="font-medium text-content">
            任务 #{job.id}
            {job.maxAttempts != null && job.state !== "succeeded" && (
              <>
                {" "}
                · 本页已尝试 {job.attempts} / {job.maxAttempts} 次
              </>
            )}
          </p>
          <RequestStats stats={job.requestStats} />
          <MirrorResult mirror={job.mirror} requestSource={job.requestSource} />
          {job.mode === "timeline" && job.archivedPosts != null && (
            <p>
              本站已存 {job.archivedPosts} 条
              {job.reportedStatuses != null && (
                <> · 抓取时主页显示 {job.reportedStatuses} 条</>
              )}
              {job.reportedMedia != null && (
                <> · 媒体帖 {job.reportedMedia} 条</>
              )}
            </p>
          )}
          {job.mode === "status" && <Replies job={job} />}
          {status === "limited" && (
            <p>
              最早于 {localTime(providerUntil)} 检查
              {sourceName(job.requestSource)}是否解除限流。
            </p>
          )}
          {job.state === "ready" &&
            Date.parse(job.routeCoolingUntil) > Date.now() && (
              <p>
                {sourceName(job.requestSource)} 接口连续出错，最早于 {localTime(job.routeCoolingUntil)}{" "}
                自动检查是否恢复。
              </p>
            )}
          {delayedStates.includes(status) && (
            <p>等待不消耗尝试次数。来源恢复后，任务按队列顺序执行。</p>
          )}
          {status === "retry" && (
            <p>重试只针对当前页，成功后下一页重新计数。</p>
          )}
          {job.requestedFrom && job.requestedUntil && (
            <p>
              请求日期（UTC）{job.requestedFrom.slice(0, 10)} 至{" "}
              {job.requestedUntil.slice(0, 10)} 前
            </p>
          )}
          {job.observedFrom && job.observedUntil && (
            <p>
              已读帖子（UTC）{job.observedFrom.slice(0, 19).replace("T", " ")}{" "}
              至 {job.observedUntil.slice(0, 19).replace("T", " ")}
            </p>
          )}
          <p>
            {endpoints[job.endpoint] || providerName(job.provider)}
            {job.mode === "window" && " · 历史搜索"}
            {job.mode === "timeline" &&
              !endpoints[job.endpoint] &&
              " · 账号时间线"}
            {job.state === "succeeded" && !job.poolProgress && (
              <> · 已读 {job.pages} 页</>
            )}
          </p>
          {job.endpoint && <p>接口 {job.endpoint}</p>}
          {status === "retry" && job.error && job.error !== "route_cooling" && (
            <p>{errorText(job.error)}</p>
          )}
          {job.error &&
            !["manual_pause", "route_cooling"].includes(job.error) && (
              <p>上次状态码 {job.error}</p>
            )}
          <p>更新于 {dateLabel(job.updatedAt, true)}</p>
        </div>
      </details>
      <div className="col-start-2 row-start-1 flex items-center gap-1 self-start">
        {tracking}
        {children}
      </div>
    </div>
  );
}

function JobNotice({ job, status, earliest, canRetry }) {
  if (visibleOnly(job))
    return <p className="mt-1">原帖已保存，回复以本次可见范围为准。</p>;
  if (status === "checking") {
    return (
      <p className="mt-1 text-secondary">
        {job.missingSources?.length
          ? `${job.missingSources.map(sourceName).join("、")}未找到账号`
          : `${job.reviewSources?.map(sourceName).join("、") || "单个来源"}返回 403`}
        ，等待其他公开来源核实。
      </p>
    );
  }
  if (job.needsCoverage) {
    if (job.nextSync)
      return (
        <p className="mt-1 text-link">
          {Date.parse(job.nextSync) > Date.now() ? (
            <>
              下次自动补查 <RunTime value={job.nextSync} />
            </>
          ) : (
            "已到补查时间，等待调度"
          )}
        </p>
      );
    if (job.recheckAfter)
      return (
        <p className="mt-1 text-link">
          第 {(job.replyRechecks ?? 0) + 1} 次评论补查 ·{" "}
          {Date.parse(job.recheckAfter) > Date.now() ? (
            <>
              最早 <RunTime value={job.recheckAfter} />
            </>
          ) : (
            "等待空闲名额"
          )}
        </p>
      );
    if (job.mode === "status")
      return <p>本轮补查已结束，仍有缺口。可在帖子菜单更新快照。</p>;
  }
  if (status === "manual") return <p>进度已保留，任务不会自动恢复。</p>;
  if (job.state === "paused" && job.error === "reply_scope_changed") {
    if (job.replyScope === "eligible")
      return <p className="mt-1 text-link">作者和原帖已核对，等待评论队列自动补位。</p>;
    if (job.replyScope === "unavailable")
      return <p className="mt-1">来源暂未提供原帖，已保留快照。手动更新时会重新查询公开来源。</p>;
  }
  if (status === "checkpoint") return <p>{states.page_budget}</p>;
  if (["paused", "dead_letter"].includes(status)) {
    return (
      <div className="mt-1 space-y-0.5">
        {job.error && job.error !== "route_cooling" && (
          <p className="text-content">
            {job.error === "timeline_owner_mismatch" && job.mode === "status"
              ? "原帖作者与记录不一致，已保留原有快照。"
              : errorText(job.error)}
          </p>
        )}
        {job.checkpointExhausted ? (
          <p>同一页多次请求失败，其他来源只读到已有内容。本轮已暂停，保留断点，可手动继续。</p>
        ) : job.unreadExhausted ? (
          <p>两个来源复查后仍未读到数据，本轮已停止。已有归档保留。</p>
        ) : status === "dead_letter" && canRetry && <p>本轮自动重试已结束，可手动重试。</p>}
      </div>
    );
  }
  if (job.state !== "ready") return null;
  const schedule =
    "mt-1 flex flex-wrap items-baseline gap-x-1.5 font-medium text-content";
  if (delayedStates.includes(status)) {
    return (
      <p className={schedule}>
        <span>
          {job.provider === "fxembed" && job.requestSource
            ? sourceName(job.requestSource)
            : "当前来源"}
          {status === "cooling" ? "接口冷却" : "限流"}
          ，恢复后自动继续
        </span>
        {earliest && (
          <span className="text-secondary">
            最早 <RunTime value={earliest} />
          </span>
        )}
      </p>
    );
  }
  if (status === "retry") {
    return (
      <p className={schedule}>
        <span>
          {earliest ? (
            <>
              最早 <RunTime value={earliest} /> 自动重试
            </>
          ) : (
            "自动重试已进入队列"
          )}
        </span>
        <span className="text-secondary">第 {job.attempts + 1} 次尝试</span>
      </p>
    );
  }
  if (status === "continue" && job.error === "page_budget")
    return (
      <p className={schedule}>
        断点已保存{earliest ? <>，最早 <RunTime value={earliest} /> 自动续抓</> : "，有空位时自动续抓。"}
      </p>
    );
  if (earliest)
    return (
      <p>
        最早 <RunTime value={earliest} />{" "}
        {status === "continue" ? "自动续抓" : "自动开始"}
      </p>
    );
  return null;
}

const row =
  "border-b border-line px-4 py-3 text-[13px] leading-5 wrap-anywhere text-secondary hover:bg-hover";
const glyph =
  "grid size-10 shrink-0 place-items-center rounded-full bg-surface text-content";
function authorHref(author) {
  return author?.id ? "/authors/" + encodeURIComponent(author.id) : null;
}

const delayedStates = ["limited", "cooling", "rate"];
const warning = "text-amber-800 [[data-theme=dark]_&]:text-amber-400";
function stateAppearance(value, partial) {
  if (partial) return ["circle-alert", warning];
  if (delayedStates.includes(value)) return ["timer", warning];
  if (["paused", "dead_letter"].includes(value))
    return ["circle-alert", "text-danger"];
  if (["manual", "disabled", "checkpoint"].includes(value))
    return ["circle-pause", "text-secondary"];
  if (value === "succeeded")
    return [
      "circle-check",
      "text-emerald-700 [[data-theme=dark]_&]:text-emerald-400",
    ];
  if (value === "retry" || value === "checking")
    return ["rotate-cw", "text-link"];
  if (value === "leased") return [null, "text-link"];
  return ["clock", "text-secondary"];
}

function useChangeHighlight(value) {
  const ref = useRef(null);
  const previous = useRef(value);
  useEffect(() => {
    if (previous.current === value) return;
    previous.current = value;
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const animation = ref.current?.animate?.(
      [
        {
          backgroundColor:
            "color-mix(in srgb, var(--color-accent) 18%, transparent)",
        },
        { backgroundColor: "transparent" },
      ],
      { duration: 200, easing: "ease-out" },
    );
    return () => animation?.cancel();
  }, [value]);
  return ref;
}

function State({ value, partial, source }) {
  const [icon, color] = stateAppearance(value, partial);
  const text =
    source && value === "limited"
      ? source + "限流"
      : source && value === "leased"
        ? source + "抓取中"
        : states[value] || value;
  const label = partial ? "待补齐" : text;
  const highlight = useChangeHighlight(label);
  return (
    <span
      ref={highlight}
      className={
        "inline-flex shrink-0 items-center gap-1 rounded text-[13px] font-medium " +
        color
      }
    >
      {value === "leased" ? (
        <span className="mr-0.5 size-2 rounded-full bg-current" />
      ) : (
        <Icon icon={"lucide:" + icon} size={14} />
      )}
      {label}
    </span>
  );
}

function LoginFlag({ open }) {
  return (
    open && (
      <button
        type="button"
        aria-haspopup="dialog"
        className={textButton + " min-h-9"}
        onClick={open}
      >
        <Icon icon="lucide:lock-keyhole" size={14} />
        需登录
      </button>
    )
  );
}

function progressLabel(job) {
  if (job.firstCapture) return job.mode === "status" ? "首次抓取单帖" : "首次抓取账号首屏";
  if (job.deferredHistory) return "历史续抓 · 已保留断点";
  if (job.replyQueue) return "评论补抓";
  if (job.recoveryRoute === "articles") return "补抓文章";
  if (job.recoveryRoute === "media") return "补抓媒体";
  if (job.recoveryRoute) return "补抓帖子";
  if (job.mode === "window") return "历史搜索";
  if (job.mode === "status") {
    if (job.poolProgress) return "评论";
    return job.replyCount == null ? "单帖" : "会话";
  }
  return (
    routes[job.endpoint?.replace("fxembed-v2-profile-", "")] || "账号时间线"
  );
}

function JobProgress({ job }) {
  const pool = job.poolProgress;
  const comments = job.mode === "status" && !!pool;
  const highlight = useChangeHighlight(
    [job.pages ?? 0, pool?.pages ?? 0].join("/"),
  );
  const poolFirst =
    pool && (pool.preferred || job.requestSource === "pool" || !job.pages);
  // Comment totals already include pool pages. Timeline walks are separate.
  const regular = (
    <p className={poolFirst ? "text-secondary" : "font-medium text-content"}>
      {pool && !comments && "主列表 · "}
      <span>{progressLabel(job)}</span>
      {job.pages > 0 && (
        <>
          {" "}
          · <span className="whitespace-nowrap">{comments && "累计"}已读 {job.pages} 页</span>
        </>
      )}
      {job.queueStage === "continue" &&
        job.hasProgress &&
        !job.pages &&
        !poolFirst &&
        " · 已有进度"}
      {job.replyQueue && job.replyExpected > 0 && !visibleOnly(job) && (
        <> · 来源记录 {job.replyExpected} 条评论</>
      )}
      {job.mode === "status" && job.replyCount != null && (
        <> · 已保存 {job.replyCount} 条评论</>
      )}
    </p>
  );
  const pooled = pool && (
    <div>
      <p
        className={
          "flex flex-wrap gap-x-2 " +
          (poolFirst ? "font-semibold text-content" : "text-secondary")
        }
      >
        <span className="whitespace-nowrap">
          小号池 · 已读 {pool.pages ?? 0} 页
        </span>
        <span className="whitespace-nowrap">
          本轮新增 {pool.added ?? 0} 条{comments && "回复"}
        </span>
      </p>
      {comments ? (
        pool.hasMore && <p>评论 · 已存断点</p>
      ) : (
        <p>
          {routes[pool.route] || "账号时间线"}
          {pool.hasMore && " · 已存断点"}
        </p>
      )}
    </div>
  );
  return (
    <div ref={highlight} className="mt-1 rounded tabular-nums">
      {poolFirst && pooled}
      {(!poolFirst || job.pages > 0 || comments) && regular}
      {!poolFirst && pooled}
    </div>
  );
}

// Manual pauses and known access restrictions retain their own controls.
// The server rechecks eligibility under the queue lock before promotion.
function runCategory(job, filter, openPrivate, canRetry) {
  if (job.provider !== "fxembed" || openPrivate || job.author?.protected)
    return null;
  if (job.state === "ready")
    return ["queued", "retry"].includes(filter) ? filter : "active";
  if (job.state === "succeeded" && job.needsCoverage) return "partial";
  if (!canRetry) return null;
  if (job.error === "post_unavailable") return "paused";
  if (/^(manual_pause|sources_forbidden|sources_missing|post_|profile_)/.test(job.error))
    return null;
  return "paused";
}

function canRetryJob(job) {
  if (!["paused", "dead_letter"].includes(job.state)) return false;
  if (job.provider !== "fxembed") return true;
  if (job.replyScope === "inactive") return false;
  if (job.error === "timeline_owner_mismatch")
    return job.mode === "status" && !!job.replyQueue;
  return ![
    "http_402", "http_410", "post_deleted", "post_restricted", "profile_restricted",
    "pool_restricted", "anchor_mismatch", "checkpoint_scope_changed",
  ].includes(job.error);
}

export function JobRow({
  job,
  filter,
  busy,
  act,
  providerUntil,
  openPrivate,
  showSource,
  tracking,
}) {
  const active = ["ready", "leased"].includes(job.state);
  const partial =
    job.needsCoverage ??
    (["media_only", "posts_only", "partial_scan"].includes(job.progress) ||
      ["partial", "status_only"].includes(job.replyState));
  const now = Date.now();
  const status = jobStatus(job, providerUntil, now);
  const earliest = latest(
    now,
    job.runAfter,
    job.routeCoolingUntil,
    job.poolProgress?.preferred && job.poolProgress.retryAt,
    job.provider === "fxembed" ? providerUntil : null,
  );
  const recheck = [
    "profile_suspended",
    "profile_suspected",
    "profile_unconfirmed",
    "post_suspended",
  ].includes(job.error);
  const canRetry = canRetryJob(job);
  const forceFilter = runCategory(job, filter, openPrivate, canRetry);
  const refreshPost = forceFilter === "paused" && job.mode === "status" &&
    job.error === "reply_scope_changed" && job.replyScope === "unavailable";
  const forceLabel =
    job.error === "reply_scope_changed"
      ? "重新核实"
      : forceFilter === "partial"
        ? "立即补抓"
        : forceFilter === "paused" || job.autoRetry
          ? "立即重试"
          : "立即开始";
  const label = active
    ? "暂停任务"
    : status === "manual"
      ? "恢复任务"
      : status === "checkpoint"
        ? "继续抓取"
        : recheck
          ? "重新查询"
          : "手动重试";
  const name = job.mode === "status" ? "帖子 " + job.target : "@" + job.target;
  return (
    <li
      className={row}
      data-job-id={job.id}
      data-reading-item={"crawl-" + job.id}
    >
      <AuthorIdentity
        author={job.author}
        handle={job.mode !== "status" ? job.target : null}
        fallback={name}
        fallbackAvatar={
          job.mode === "status" ? (
            <span className={glyph}>
              <Icon icon="lucide:messages-square" size={21} />
            </span>
          ) : null
        }
        href={
          authorHref(job.author) ||
          (job.saved && job.mode === "status"
            ? "/posts/" + encodeURIComponent(job.target)
            : null)
        }
        trailing={
          <State
            value={status}
            source={
              showSource && job.provider === "fxembed"
                ? sourceName(job.requestSource)
                : null
            }
            partial={job.state === "succeeded" && partial}
          />
        }
      >
        {job.mode === "status" && job.author?.id && (
          <p className="truncate">
            {job.saved ? (
              <Link
                prefetch={false}
                className="hover:underline text-link"
                href={"/posts/" + encodeURIComponent(job.target)}
              >
                {name}
              </Link>
            ) : (
              name
            )}
          </p>
        )}
        <JobProgress job={job} />
        {["paused", "dead_letter"].includes(job.state) &&
          /^(sources_forbidden|pool_restricted|(post|profile)_(restricted|protected|login_required))$/.test(
            job.error,
          ) && (
            <span
              className={
                "mt-1 inline-flex items-center gap-1 rounded-full bg-amber-500/10 px-2 py-0.5 font-medium " +
                warning
              }
            >
              <Icon icon="lucide:lock-keyhole" size={13} />
              {job.error === "sources_forbidden"
                ? "多源 403 · 待核实"
                : "访问受限"}
            </span>
          )}
        {active && (job.coverageCheck || job.replyRechecks > 0) && (
          <p className="text-link">
            {job.coverageCheck
              ? job.poolProgress
                ? "补查范围 · 帖子和本人回复"
                : "本轮优先补查帖子和本人回复"
              : "第 " + job.replyRechecks + " 次补查缺失评论"}
          </p>
        )}
        <LoginFlag open={openPrivate} />
        {job.state === "succeeded" &&
          !job.replyState &&
          states[job.progress] && <p>{states[job.progress]}</p>}
        {job.state === "ready" && !!job.readySources?.length && (
          <p className="mt-1 text-secondary">
            共享队列 · {job.readySources.map(sourceName).join("、")}可接手
          </p>
        )}
        <JobNotice job={job} status={status} earliest={earliest} canRetry={canRetry} />
        {canVerifyAuthor(job) && (
          <VerifyAuthor handle={job.target} busy={busy} act={act} />
        )}
        <JobDetails
          job={job}
          status={status}
          providerUntil={providerUntil}
          tracking={tracking}
        >
          {forceFilter && (
            <button
              type="button"
              className={
                textButton +
                " min-h-10 shrink-0 px-1 font-semibold disabled:opacity-50"
              }
              disabled={busy}
              onClick={() =>
                refreshPost
                  ? act("/crawl", null, {
                      text: "https://x.com/i/web/status/" + job.target,
                      refresh: true,
                    })
                  : act("/jobs/force-run", null, {
                      filter: forceFilter,
                      id: String(job.id),
                    })
              }
            >
              {refreshPost ? "更新公开快照" : forceLabel}
            </button>
          )}
          {(active || (!forceFilter && canRetry)) &&
            !["unavailable", "inactive"].includes(job.replyScope) && (
              <button
                type="button"
                aria-label={label}
                title={label}
                className={
                  forceFilter ? iconButton : button + " my-0.5 shrink-0"
                }
                disabled={busy}
                onClick={() =>
                  act(
                    "/jobs/" + job.id + (active ? "/pause" : "/retry"),
                    active
                      ? "任务已暂停，进度已保留。"
                      : job.provider === "fxembed" &&
                          Date.parse(providerUntil) > now
                        ? "任务已重新排队，限流解除后自动继续。"
                        : "任务已重新排队，按原进度继续。",
                  )
                }
              >
                {forceFilter ? <Icon icon="lucide:pause" size={17} /> : label}
              </button>
            )}
        </JobDetails>
      </AuthorIdentity>
    </li>
  );
}

export function TargetRow({
  onPolicyChange,
  target,
  busy,
  act,
  onFailures,
  openPrivate,
  providerUntil,
}) {
  const prefix = "/targets/" + encodeURIComponent(target.handle) + "/";
  const suspended = target.remoteState === "suspended";
  const disabled = target.state === "disabled";
  const failed = ["paused", "dead_letter"].includes(target.state);
  const once = target.capturePolicy?.scheduled === false;
  const idle = once && target.state === "waiting";
  const pending = !idle && ["waiting", "ready"].includes(target.state);
  const now = Date.now();
  const limited =
    !disabled &&
    !failed &&
    !idle &&
    target.source === "fxembed" &&
    Date.parse(providerUntil) > now;
  const next = latest(
    now,
    pending && target.nextSync,
    limited && providerUntil,
  );
  return (
    <li className={row} data-reading-item={"crawl-account-" + target.handle}>
      <AuthorIdentity
        author={target.author}
        handle={target.handle}
        href={authorHref(target.author)}
        trailing={
          <State
            value={suspended ? "suspended" : idle ? "once" : limited ? "limited" : target.state}
          />
        }
      >
        <LoginFlag open={openPrivate} />
        <p>
          {providerName(target.source)}{once && !idle && " · 仅同步这一次"} ·{" "}
          {target.lastSuccess
            ? "上次同步 " + dateLabel(target.lastSuccess, true)
            : target.headSaved
              ? "首屏已保存 · 暂无完整同步记录"
              : target.state === "syncing" && !suspended
                ? target.poolAdded > 0
                  ? `号池已保存 ${target.poolAdded} 条 · 正在核对首屏`
                  : "等待首屏"
                : "尚无同步记录"}
        </p>
        {!disabled && !suspended && target.historyJobs > 0 && (
          <p className="tabular-nums">历史续抓 {target.historyJobs} 项</p>
        )}
        {suspended ? (
          <p>已停止抓取，仍可查看归档。</p>
        ) : disabled ? (
          <p>{once ? "本次同步已暂停，恢复后继续。" : "已停止定时检查新帖，恢复同步后继续。"}</p>
        ) : failed ? (
          <p>上次同步中断，请查看待处理任务。</p>
        ) : idle ? (
          <p>
            {target.historyJobs > 0
              ? "正在继续本次抓取，结束后不会定时更新。"
              : "不会定时更新。点击立即同步可再抓取一次。"}
          </p>
        ) : limited ? (
          <p>
            额度恢复后自动继续，最早 <RunTime value={next} />
          </p>
        ) : pending && next ? (
          <p>
            下次同步 <RunTime value={next} />
          </p>
        ) : target.state === "syncing" ? (
          <p>任务正在排队或执行，可在抓取队列查看进度。</p>
        ) : (
          <p>已到同步时间，等待安排任务。</p>
        )}
        {!suspended && <div className="mt-2 flex flex-wrap items-center justify-end gap-4">
          <CaptureSettings compact target={target} refresh={onPolicyChange} />
          {failed ? (
            <button className={textButton} onClick={onFailures}>
              查看待处理任务
            </button>
          ) : (
            <>
              {target.state === "waiting" && !limited && (
                <button
                  className={textButton}
                  disabled={busy}
                  onClick={() => act(prefix + "sync", "已安排立即同步。")}
                >
                  立即同步
                </button>
              )}
              {(!idle || target.historyJobs > 0) && (
                <button
                  className={button}
                  disabled={busy}
                  onClick={() =>
                    act(
                      prefix + (disabled ? "resume" : "pause"),
                      (disabled ? "已恢复" : "已暂停") + (once ? "本次同步。" : "定时同步。"),
                    )
                  }
                >
                  {disabled ? "恢复同步" : "暂停同步"}
                </button>
              )}
            </>
          )}
        </div>}
      </AuthorIdentity>
    </li>
  );
}
