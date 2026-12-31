"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { ArchiveDialog } from "./ArchiveDialog";
import { api, dateLabel } from "./client";
import Icon from "./Icon";
import { CaptureSettings } from "./CapturePlan";
import { AuthorIdentity } from "./Shared";
import { button, primary } from "./styles";

const outcomes = {
  ok: "查询成功",
  empty: "本次无新增内容",
  denied: "当前账号无查看权限",
  session: "会话已失效",
  rate: "来源限流",
  failed: "查询失败",
  mismatch: "身份不符，未保存",
  running: "正在查询",
  missing: "未找到目标",
};
const blocks = {
  session: "会话已失效，请在本机更新会话并重新离线加密。",
  rate: "个人会话已限流",
  busy: "个人会话正在处理其他查询，请等上一次查询完成。",
  interval: "查询间隔内",
  quota: "个人会话额度已用完",
  provider: "全局限流等待",
};
const name = (item) =>
  item.kind === "status" ? "帖子 " + item.target : "@" + item.target;
const needsReview = (item) => item.reason === "sources_forbidden";
function reason(item) {
  if (needsReview(item)) return "多源 403 · 待核实";
  const subject = item.kind === "status" ? "原帖" : "账号";
  return subject + (item.reason === "protected" ? "受保护" : "需登录");
}

const runLabels = {
  queued: "已排队",
  running: "正在归档",
  waiting: "等待中",
  retry: "等待重试",
  quota: "额度用尽，已停止",
  done: "已完成",
  stopped: "已停止",
  failed: "需处理",
};
const isActive = (item) =>
  ["queued", "running", "waiting", "retry"].includes(item.run?.state);
const skipsReposts = (item) =>
  item.kind === "timeline" && item.capturePolicy?.repost === false;
const skipsRepostsLabel = "按账号抓取设置跳过转帖";
const savedLabel = (item) =>
  item.saved == null
    ? "正在统计…"
    : (item.kind === "timeline" ? "累计已存 " : "已存 ") + item.saved + " 条";

// A refresh may be older than the POST response. Keep the acknowledgement
// until the dashboard sees that run, including jobs which finish in one tick.
export function usePrivateActions(session, refresh) {
  const [pending, setPending] = useState(null);
  const [responses, setResponses] = useState({});
  const lock = useRef(false);
  useEffect(() => {
    if (!session) return;
    const synced = Object.values(responses).filter((result) => {
      const row = session.targets.find((item) => item.id === result.id);
      if (!row) return true;
      if (!result.accepted) return false;
      if (result.path === "stop") return !isActive(row);
      // Another administrator may already have superseded this run.
      if (result.runId)
        return row.run?.runId && BigInt(row.run.runId) >= BigInt(result.runId);
      return row.run && (isActive(row) || row.run.state !== result.previous);
    });
    if (synced.length)
      setResponses((current) => {
        const next = { ...current };
        for (const result of synced)
          if (next[result.id] === result) delete next[result.id];
        return next;
      });
  }, [responses, session]);

  async function send(path, body) {
    if (lock.current || responses[body.id]?.accepted) return;
    lock.current = true;
    setPending({ path, id: body.id });
    function setFeedback(result) {
      setResponses((current) => {
        const next = { ...current };
        if (result) next[body.id] = result;
        else delete next[body.id];
        return next;
      });
    }
    setFeedback(null);
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20000);
    try {
      const result = await api("/private-fx/" + path, {
        method: "POST",
        body: JSON.stringify(body),
        redirect: "error",
        signal: controller.signal,
      });
      if (
        result.id !== body.id ||
        result.state !== (path === "run" ? "queued" : "stopped")
      )
        throw new Error("Unexpected task response");
      setFeedback({
        id: body.id,
        path,
        runId: result.runId,
        accepted: true,
        previous: session.targets.find((row) => row.id === body.id)?.run?.state,
      });
    } catch (e) {
      setFeedback({
        id: body.id,
        error:
          e.status && e.status < 500
            ? e.message
            : "未收到服务器确认。请先刷新进度，避免重复提交。",
      });
    } finally {
      clearTimeout(timeout);
      lock.current = false;
      setPending(null);
      refresh();
    }
  }
  return { pending, responses, send, refresh };
}

function TargetIdentity({ item, children }) {
  const post = item.kind === "status";
  const uid = item.author?.id ?? item.authorId;
  return (
    <AuthorIdentity
      href={
        uid && (item.author || !post)
          ? "/authors/" + encodeURIComponent(uid)
          : undefined
      }
      as="span"
      author={item.author}
      handle={post ? null : item.target}
      fallback={name(item)}
      fallbackAvatar={
        post && (
          <span className="grid size-10 shrink-0 place-items-center rounded-full bg-surface text-content">
            <Icon icon="lucide:message-square" size={19} />
          </span>
        )
      }
    >
      <span className="block text-[13px] leading-5 wrap-anywhere text-secondary">
        {post && (item.author?.handle || item.author?.name) && (
          <span className="block">{name(item)}</span>
        )}
        {children}
      </span>
    </AuthorIdentity>
  );
}

function LocalTime({ at }) {
  const date = new Date(at);
  return (
    <time
      className="whitespace-nowrap"
      dateTime={at}
      title={date.toLocaleString("zh-CN", { hour12: false })}
    >
      {date.toDateString() !== new Date().toDateString() &&
        date.toLocaleDateString("zh-CN") + " "}
      {date.toLocaleTimeString("zh-CN", { hour12: false })}
    </time>
  );
}

const listingNames = {
  profile_result: "备用账号资料",
  replies: "含回复时间线",
  profile_replies: "备用含回复时间线",
  statuses: "普通帖子列表",
  profile_statuses: "备用帖子列表",
  media: "媒体列表",
  articles: "文章列表",
  profile_articles: "备用文章列表",
  status: "单帖",
  by_id: "备用单帖",
  by_rest_ids: "单帖查询（三）",
  by_ids: "单帖查询（四）",
};

function limitedListing(item) {
  return (
    item.kind === "timeline" &&
    item.run?.state === "done" &&
    [
      "statuses",
      "profile_statuses",
      "media",
      "articles",
      "profile_articles",
    ].includes(item.run.listing)
  );
}

function hasContinuation(item) {
  return (
    item.action === "next" &&
    item.run?.state === "done" &&
    ["replies", "profile_replies"].includes(item.run.listing)
  );
}

function progressLabel(item) {
  return hasContinuation(item) ? "已保留断点" : runLabels[item.run.state];
}

function RunProgress({ item, session, providerUntil, compact }) {
  const { run } = item;
  const active = isActive(item);
  const binding = firstBinding(item);
  const { blocked, nextAt } = cooldown(session, binding);
  const resumeAt = quotaRecovery(item, session);
  const exhausted = !binding && (!!resumeAt || !!quotaReason(session));
  const automatic =
    ["queued", "waiting", "retry"].includes(run.state) &&
    session.enabled &&
    !exhausted &&
    blocked !== "session";
  const when = latest(run.nextAt, nextAt, providerUntil);
  const partial =
    run.state !== "failed" && (run.partial ?? limitedListing(item));
  const tone =
    partial || ["failed", "quota"].includes(run.state)
      ? "text-amber-700 dark:text-amber-400"
      : active
        ? "text-link"
        : "text-content";
  return (
    <span className="block text-[13px] leading-5 tabular-nums text-secondary">
      <span className={"font-semibold " + tone}>
        {run.rechecking && active
          ? "复查本人回复"
          : run.state === "retry" && run.retries > 0
            ? "等待第 " + run.retries + " 次重试"
            : run.state === "quota" && !exhausted
              ? "已停止"
              : partial
                ? "待补齐"
                : (progressLabel(item) ?? "进度更新中")}
      </span>
      {compact && (
        <>
          {" "}
          · <span className="whitespace-nowrap">{savedLabel(item)}</span>
        </>
      )}
      {" · "}
      <span className="whitespace-nowrap">{run.requests} 次请求</span>
      {item.kind !== "status" && (
        <>
          {" "}
          · <span className="whitespace-nowrap">{run.pages} 页</span>
          {active && run.noGrowthPages > 0 && (
            <span className="whitespace-nowrap">
              {" "}
              · 连续 {run.noGrowthPages} 页无新增
            </span>
          )}
          {Number.isInteger(item.savedReplies) && (
            <span className="whitespace-nowrap">
              {" "}
              · 含本人回复 {item.savedReplies} 条
            </span>
          )}
        </>
      )}
      {listingNames[run.listing] && (
        <span className="block">{listingNames[run.listing]}</span>
      )}
      {(compact || active) && item.kind === "timeline" && (
        <span className="block empty:hidden">
          {skipsReposts(item)
            ? skipsRepostsLabel
            : item.includeReposts && "包含转推"}
        </span>
      )}
      {partial && automatic && run.recoveryRound > 0 && (
        <span className="block text-link">
          已保存可见内容 · 第 {run.recoveryRound} 轮补查
        </span>
      )}
      {run.message && (
        <span className="block wrap-anywhere">
          {run.state === "failed" && "上次任务已停止。"}
          {run.message}
        </span>
      )}
      {run.state === "quota" && (
        <span className="block">
          已保存进度，
          {resumeAt ? (
            <>
              <LocalTime at={resumeAt} /> 后手动继续
            </>
          ) : exhausted ? (
            "额度恢复后手动继续"
          ) : (
            "可手动继续"
          )}
          。
        </span>
      )}
      {automatic && (
        <span className="block">
          {Date.parse(when) > Date.now() ? (
            <>
              <LocalTime at={when} />{" "}
            </>
          ) : (
            "后台将"
          )}
          <span className="whitespace-nowrap">
            {run.state === "retry"
              ? "自动重试"
              : run.requests > 0
                ? "自动继续"
                : "自动开始"}
          </span>
        </span>
      )}
    </span>
  );
}

export function matchPrivate(items, open) {
  const ids = new Map();
  const targets = new Map();
  for (const item of items ?? []) {
    // An inconclusive review cannot label other rows for the same handle.
    if (needsReview(item)) continue;
    ids.set(item.id, item);
    const key = item.kind + ":" + item.target.toLowerCase();
    if (!targets.has(key)) targets.set(key, item);
  }
  return (row) => {
    if ((row.provider ?? row.source) !== "fxembed") return;
    const item =
      ids.get(row.id) ??
      targets.get(
        (row.mode ?? "timeline") +
          ":" +
          (row.target ?? row.handle)?.toLowerCase(),
      );
    if (item) return () => open(item.id);
  };
}

function budgets(session) {
  const windows = [];
  if (session.minuteLimit != null)
    windows.push(["1 分钟", session.minuteUsed, session.minuteLimit]);
  if (session.hourlyLimit != null)
    windows.push(["1 小时", session.hourlyUsed, session.hourlyLimit]);
  windows.push(["24 小时", session.used, session.limit]);
  return windows;
}

const firstBinding = (item) =>
  item.action === "profile" && item.freeBinding === true;

function cooldown(session, binding) {
  if (!binding || session.bindingBlocked === undefined) return session;
  if (!session.bindingBlocked && session.blocked && session.blocked !== "quota")
    return session;
  return {
    blocked: session.bindingBlocked,
    nextAt: session.bindingNextAt,
  };
}

function latest(...times) {
  return times.reduce(
    (at, value) => (Date.parse(value) > (Date.parse(at) || 0) ? value : at),
    null,
  );
}

function quotaReason(session) {
  for (const [period, used, limit] of budgets(session).reverse()) {
    if (!Number.isFinite(used) || !Number.isFinite(limit))
      return "额度暂不可用";
    if (used >= limit) return "已用完 " + period + "额度";
  }
  return session.blocked === "quota" ? blocks.quota : "";
}

function quotaRecovery(item, session) {
  if (item?.run?.state !== "quota") return null;
  const until = latest(item.run.nextAt, quotaReason(session) && session.nextAt);
  return Date.parse(until) > Date.now() ? until : null;
}

function availability(session, providerUntil, binding = false) {
  if (!session.enabled) return "个人会话未启用";
  const { blocked, nextAt } = cooldown(session, binding);
  if (blocked === "session") return blocks.session;
  if (providerUntil) return blocks.provider;
  if (blocked && blocked !== "quota") return blocks[blocked] ?? "暂不可用";
  const quota = binding ? "" : quotaReason(session);
  if (quota) return quota;
  if (Date.parse(nextAt) > Date.now()) return blocks.interval;
  return "";
}

function Budget({ session, providerUntil, item }) {
  const binding = item && firstBinding(item);
  const block = availability(session, providerUntil, binding);
  const { blocked, nextAt } = cooldown(session, binding);
  const until = latest(providerUntil, nextAt);
  const running = item ? isActive(item) : !!session.activeId;
  const showReason =
    block && (!running || blocked === "session" || blocked === "quota");
  return (
    <div className="text-[13px] leading-5 tabular-nums text-secondary">
      <div className="flex flex-wrap gap-x-4 gap-y-0.5">
        {budgets(session).map(([period, used, limit]) => (
          <span key={period}>
            近 {period}已用{" "}
            <b className="font-semibold text-content">
              {used} / {limit}
            </b>{" "}
            次
          </span>
        ))}
      </div>
      <p>
        全站串行 · 每次间隔{" "}
        {session.interval % 60 === 0
          ? session.interval / 60 + " 分钟"
          : session.interval + " 秒"}
      </p>
      {showReason && (
        <p className="mt-1 font-medium text-amber-700 dark:text-amber-400">
          {block}
          {session.enabled &&
            blocked !== "session" &&
            !quotaRecovery(item, session) &&
            Date.parse(until) > Date.now() && (
              <>
                {" "}
                ·{" "}
                <span className="inline-block">
                  预计恢复 <LocalTime at={until} />
                </span>
              </>
            )}
        </p>
      )}
    </div>
  );
}

function quotaLabel(session, providerUntil) {
  if (!session.enabled) return "个人会话未启用";
  if (session.activeId) {
    const active = session.targets.find((item) => item.id === session.activeId);
    return runLabels[active?.run?.state] ?? "已有任务";
  }
  const retries = session.targets.filter(
    (item) => item.run?.state === "retry",
  ).length;
  if (availability(session, providerUntil)) {
    if (
      session.targets.some(firstBinding) &&
      !availability(session, providerUntil, true)
    )
      return "可首次绑定";
    if (quotaReason(session)) return "额度已用完";
    if (!retries)
      return session.blocked === "interval" && !providerUntil
        ? "可排队等待"
        : "查询暂停";
  }
  if (retries) return "自动重试 " + retries + " 项";
  const remaining = budgets(session).map(([, used, limit]) => limit - used);
  return "可用 " + Math.min(...remaining) + " 次";
}

export function PrivateFilter({ session, providerUntil, selected, toggle }) {
  const review = session.targets.filter(needsReview).length;
  const login = session.targets.length - review;
  return (
    <button
      type="button"
      aria-pressed={selected}
      onClick={toggle}
      className="flex min-h-11 w-full items-center gap-2 border-b border-line px-4 py-1.5 text-sm text-link hover:bg-hover aria-pressed:bg-accent/10"
    >
      <Icon
        icon={review ? "lucide:circle-help" : "lucide:lock-keyhole"}
        size={16}
      />
      <span className="flex min-w-0 flex-wrap gap-x-2 font-medium tabular-nums">
        {(login > 0 || !review) && <span>需登录 {login} 项</span>}
        {review > 0 && <span>待核实 {review} 项</span>}
      </span>
      <span className="ml-auto min-w-0 truncate text-[13px] text-secondary">
        {selected ? "收起" : quotaLabel(session, providerUntil)}
      </span>
      <Icon icon={selected ? "lucide:x" : "lucide:chevron-right"} size={16} />
    </button>
  );
}

function ArchiveLink({ item }) {
  const status = item.kind === "status";
  const id = status ? item.postId : (item.authorId ?? item.author?.id);
  if (!id) return null;
  return (
    <Link
      href={(status ? "/posts/" : "/authors/") + encodeURIComponent(id)}
      prefetch={false}
      className="inline-flex min-h-10 items-center gap-1 text-sm font-medium text-link hover:underline"
    >
      {status ? "查看归档帖子" : "查看作者主页"}
      <Icon icon="lucide:arrow-up-right" size={15} />
    </Link>
  );
}

export function PrivateList({
  session,
  policies = {},
  refresh,
  providerUntil,
  open,
  busy,
  retryPublic,
}) {
  return (
    <>
      <div className="border-b border-line px-4 py-3">
        <h3 className="mb-1 font-bold">个人会话</h3>
        <Budget session={session} providerUntil={providerUntil} />
        <p className="mt-1 text-[13px] leading-5 text-secondary">
          每个账号单独确认。来源拒绝访问时立即停止。同一页连续失败 5 次或补查 3
          轮后仍有缺口，将保留进度并停止自动重试。
        </p>
        {session.targets.some(needsReview) && (
          <p className="mt-1 text-[13px] leading-5 text-secondary">
            多个公开来源返回 403
            时，暂时无法判断原因。公开重试不会调用个人会话。
          </p>
        )}
      </div>
      {session.targets.length === 0 ? (
        <p className="p-6 text-center text-sm text-secondary">
          暂无需要登录的任务
        </p>
      ) : (
        <ul>
          {session.targets.map((item) => (
            <li
              key={item.id}
              data-reading-item={"crawl-private-" + item.id}
              className="border-b border-line"
            >
              <div className="flex w-full items-start gap-3 px-4 pt-3 pb-1 text-left hover:bg-hover">
                <TargetIdentity item={item}>
                  <button
                    type="button"
                    className="block min-h-9 w-full text-left"
                    aria-label={
                      "查看" +
                      (item.kind === "timeline" ? "账号 " : "") +
                      name(item)
                    }
                    aria-description={
                      [
                        item.author?.name,
                        item.author?.protected && "受保护账号",
                        reason(item),
                        item.run && progressLabel(item),
                      ]
                        .filter(Boolean)
                        .join("，") || undefined
                    }
                    aria-haspopup="dialog"
                    onClick={() => open(item.id)}
                  >
                    <span className="block">
                      <span
                        className={
                          needsReview(item)
                            ? "font-medium text-amber-700 dark:text-amber-400"
                            : ""
                        }
                      >
                        {reason(item)}
                      </span>
                      {!item.run && <> · {savedLabel(item)}</>}
                    </span>
                    {firstBinding(item) && (
                      <span className="block text-link">
                        首次绑定不计入额度
                      </span>
                    )}
                    {item.run ? (
                      <RunProgress
                        compact
                        item={item}
                        session={session}
                        providerUntil={providerUntil}
                      />
                    ) : (
                      <span className="block">
                        {outcomes[item.lastResult] ?? "发现于"} ·{" "}
                        {dateLabel(item.lastAt ?? item.observedAt, true)}
                      </span>
                    )}
                  </button>
                </TargetIdentity>
                <button
                  type="button"
                  className="grid size-10 shrink-0 place-items-center rounded-full text-secondary hover:bg-surface"
                  aria-label={"任务详情 " + name(item)}
                  aria-haspopup="dialog"
                  onClick={() => open(item.id)}
                >
                  <Icon icon="lucide:chevron-right" size={16} />
                </button>
              </div>
              <div className="ml-[68px] flex flex-wrap gap-x-4 empty:h-2">
                <ArchiveLink item={item} />
                {item.kind === "timeline" &&
                  Object.hasOwn(policies, item.target.toLowerCase()) && (
                    <CaptureSettings
                      compact
                      refresh={refresh}
                      target={{
                        handle: item.target,
                        author: item.author,
                        capturePolicy: policies[item.target.toLowerCase()],
                      }}
                    />
                  )}
                {needsReview(item) &&
                  item.canRetryPublic &&
                  !isActive(item) && (
                    <button
                      type="button"
                      className="min-h-10 text-sm font-medium text-link hover:underline disabled:opacity-50"
                      disabled={busy}
                      aria-label={"公开重试 " + name(item)}
                      onClick={() => retryPublic(item.id)}
                    >
                      公开重试
                    </button>
                  )}
              </div>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

function Review({
  item,
  binding,
  quota,
  includeReposts,
  setIncludeReposts,
  pending,
}) {
  const changed = includeReposts !== !!item.includeReposts;
  return (
    <div className="space-y-2 border-t border-line pt-4 text-sm leading-5">
      <h3 className="font-bold text-content">本次归档范围</h3>
      {item.kind === "timeline" && (
        <button
          role="switch"
          aria-label="包含转推"
          aria-checked={includeReposts}
          type="button"
          disabled={pending || skipsReposts(item)}
          onClick={() => setIncludeReposts(!includeReposts)}
          className="flex w-full items-start gap-3 rounded-xl py-2 text-left disabled:opacity-60"
        >
          <Icon icon="lucide:repeat-2" size={20} />
          <span className="min-w-0 flex-1">
            <span className="block text-[15px] font-semibold">包含转推</span>
            <span className="mt-1 block text-[13px] text-secondary">
              {skipsReposts(item)
                ? skipsRepostsLabel + "。如需归档，请先修改该账号的抓取设置。"
                : includeReposts
                  ? "只对 @" +
                    item.target +
                    " 生效。归档后在作者页「转帖」查看，受限原帖仅留转推记录。"
                  : "默认跳过转推。确认后只为 @" + item.target + " 记住选择。"}
            </span>
          </span>
          <span
            aria-hidden
            className={
              "flex h-5 w-[34px] shrink-0 items-center rounded-full p-0.5 transition-colors " +
              (includeReposts ? "bg-accent" : "bg-secondary")
            }
          >
            <span
              className={
                "size-4 rounded-full bg-white transition-transform " +
                (includeReposts ? "translate-x-[14px]" : "")
              }
            />
          </span>
        </button>
      )}
      <p>
        {item.action === "status" ? (
          "仅查询这条帖子，每次请求计入 1 次额度。"
        ) : (
          <>
            {item.action === "profile" &&
              (binding
                ? "首次绑定不计入额度，重试计入额度。"
                : "本次验证计入 1 次额度。")}
            {binding && quota
              ? "当前仅能绑定，时间线需在额度恢复后手动继续。"
              : includeReposts && item.repostsToRepair > 0
                ? `有 ${item.repostsToRepair} 条旧转帖待核对。先匹配本地原帖，仍有缺失时从首页复查一次，补齐作者和正文。每页计入 1 次额度。`
                : changed
                  ? "两种范围分别保存进度。首次使用从首页开始，每页计入 1 次额度。"
                  : limitedListing(item)
                    ? "本次优先复查本人回复，保留其他列表的断点。每次切换接口和重试均计入额度。"
                    : (item.action === "next"
                        ? "从下一页继续，"
                        : "从时间线首页开始，") +
                      "后台自动翻页，每页计入 1 次额度。"}
          </>
        )}
        关闭页面不影响任务。
      </p>
      <p className="text-[13px] text-secondary">
        请仅归档你有权查看的内容。受保护内容仅管理员和获得对应访问权限的用户可见。媒体进入现有下载队列。
      </p>
    </div>
  );
}

export function PrivateDialog({
  item,
  session,
  providerUntil,
  close,
  actions,
}) {
  const { send, pending, responses, refresh } = actions;
  const [choice, setChoice] = useState(null);
  const includeReposts =
    !skipsReposts(item) && (choice ?? !!item.includeReposts);
  const needsRepostGrant =
    item.kind === "timeline" &&
    item.capturePolicy?.original === false &&
    item.capturePolicy?.reply === false &&
    item.capturePolicy?.article !== true &&
    !includeReposts;
  const response = responses[item.id];
  const waiting = response?.accepted;
  const active = session.activeId === item.id || isActive(item);
  const other = !!session.activeId && session.activeId !== item.id;
  const binding = firstBinding(item);
  const quota = !!quotaReason(session) || !!quotaRecovery(item, session);
  const blocked = availability(session, providerUntil, binding);
  const mayWait = blocked === blocks.interval && (binding || !quota);
  const enabled = session.enabled && session.activeId !== undefined;
  const action = ["profile", "timeline", "next", "status"].includes(
    item.action,
  );
  const disabled =
    !!pending ||
    !!waiting ||
    (!active &&
      (other ||
        !action ||
        needsRepostGrant ||
        (!binding && quota) ||
        (!!blocked && !mayWait)));
  const resume =
    hasContinuation(item) && includeReposts === !!item.includeReposts;
  const label =
    item.run?.state === "quota" || resume
      ? "继续归档"
      : item.run?.state === "failed"
        ? "重新启动"
        : item.run?.state === "done"
          ? "再次归档"
          : "确认归档";
  function start() {
    send("run", {
      id: item.id,
      action: item.action,
      confirm: true,
      ...(item.kind === "timeline" && (includeReposts || item.includeReposts)
        ? { includeReposts }
        : {}),
      ...(needsReview(item) ? { reviewedAt: item.observedAt } : {}),
      ...(binding ? { freeBinding: true } : {}),
    });
  }
  const hint = active
    ? "无需再次确认，后台会继续处理。"
    : other
      ? "已有任务，请等待完成。"
      : !action
        ? "任务已变化，请刷新进度。"
        : mayWait
          ? "提交后排队等待，恢复后自动开始。"
          : blocked || (!binding && quota)
            ? "请等待恢复后再启动。"
            : pending
              ? "正在更新其他任务，请稍候。"
              : item.run?.state === "failed"
                ? "请核对上次停止原因。重新启动会保留已有归档。"
                : resume
                  ? "可手动继续检查更早的帖子，已有内容会保留。"
                  : item.run?.state === "done"
                    ? "本轮已结束，无需再次确认。"
                    : "确认一次即可，任务将在后台执行。";

  return (
    <ArchiveDialog name="个人会话" close={close}>
      <div className="space-y-4">
        <TargetIdentity item={item}>
          <span>{reason(item)}</span>
        </TargetIdentity>
        {needsReview(item) && (
          <p className="text-sm leading-5 text-secondary">
            多个公开来源都返回了
            403，无法判断是否需要登录。经你授权后，个人会话仍可能无法读取。
          </p>
        )}
        <div role="status" className="rounded-2xl bg-surface px-4 py-3 text-sm">
          <div className="flex flex-wrap items-center justify-between gap-x-2">
            <span className="font-semibold">{savedLabel(item)}</span>
            <ArchiveLink item={item} />
          </div>
          {item.run && !waiting && (
            <RunProgress
              item={item}
              session={session}
              providerUntil={providerUntil}
            />
          )}
        </div>
        <Budget session={session} providerUntil={providerUntil} item={item} />
        {enabled && !active && !waiting && (
          <Review
            {...{ item, binding, quota, includeReposts }}
            setIncludeReposts={setChoice}
            pending={!!pending}
          />
        )}
      </div>
      {enabled && (
        <div className="sticky -bottom-5 z-10 -mx-5 -mb-5 mt-4 border-t border-line bg-canvas px-5 py-4">
          {response?.error && (
            <p role="alert" className="mb-3 text-sm wrap-anywhere text-danger">
              {response.error}{" "}
              <button className="text-link" onClick={refresh}>
                刷新进度
              </button>
            </p>
          )}
          {waiting ? (
            <div
              className="flex min-h-11 items-center gap-2 text-sm font-semibold text-link"
              role="status"
            >
              <Icon icon="lucide:circle-check" />
              {response.path === "run"
                ? "已排队，正在同步进度。"
                : "已停止，正在同步进度。"}
              <button className="ml-auto shrink-0" onClick={refresh}>
                刷新进度
              </button>
            </div>
          ) : (
            <div
              className={
                "flex items-center justify-between gap-3 " +
                (active ? "flex-row-reverse" : "")
              }
            >
              <span
                className="text-[13px] leading-5 text-secondary"
                role="status"
              >
                {pending?.id === item.id
                  ? "等待服务器确认，请勿重复点击。"
                  : !active && needsRepostGrant
                    ? "此账号只抓取转帖，请先开启「包含转推」。"
                    : hint}
              </span>
              {active ? (
                <button
                  className={button + " min-h-11 shrink-0"}
                  disabled={disabled}
                  onClick={(e) => {
                    if (e.detail < 2) send("stop", { id: item.id });
                  }}
                >
                  {pending?.path === "stop" ? "正在停止…" : "停止任务"}
                </button>
              ) : (
                <button
                  key="submit"
                  className={primary + " min-h-11 shrink-0"}
                  disabled={disabled}
                  onClick={(e) => {
                    if (e.detail < 2) start();
                  }}
                >
                  {pending?.id === item.id && pending.path === "run" ? (
                    <>
                      <Icon
                        icon="lucide:loader-circle"
                        className="motion-safe:animate-spin"
                        size={17}
                      />
                      正在提交…
                    </>
                  ) : (
                    label
                  )}
                </button>
              )}
            </div>
          )}
        </div>
      )}
    </ArchiveDialog>
  );
}
