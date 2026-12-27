"use client";

import Link from "next/link";
import { useRef, useState } from "react";
import { ArchiveDialog } from "./ArchiveDialog";
import { dateLabel, mutate } from "./client";
import Icon from "./Icon";
import { button, field, primary } from "./styles";

const actions = {
  profile: "验证账号",
  timeline: "查询时间线首页",
  next: "查询下一页",
  status: "查询单帖",
};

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
const reason = (item) => (item.reason === "protected" ? "受保护" : "需登录");

export function matchPrivate(items, open) {
  const ids = new Map();
  const targets = new Map();
  for (const item of items ?? []) {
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

function availability(session, providerUntil, binding = false) {
  if (!session.enabled) return "个人会话未启用";
  const { blocked, nextAt } = cooldown(session, binding);
  if (blocked === "session") return blocks.session;
  if (providerUntil) return blocks.provider;
  if (blocked && blocked !== "quota") return blocks[blocked] ?? "暂不可用";
  if (!binding) {
    for (const [period, used, limit] of budgets(session).reverse()) {
      if (!Number.isFinite(used) || !Number.isFinite(limit))
        return "额度暂不可用";
      if (used >= limit) return "已用完 " + period + "额度";
    }
  }
  if (blocked === "quota") return blocks.quota;
  if (Date.parse(nextAt) > Date.now()) return blocks.interval;
  return "";
}

function Budget({ session, providerUntil, binding = false }) {
  const block = availability(session, providerUntil, binding);
  const { blocked, nextAt } = cooldown(session, binding);
  const until =
    Date.parse(providerUntil) > (Date.parse(nextAt) || 0)
      ? providerUntil
      : nextAt;
  return (
    <div className="text-[13px] leading-5 tabular-nums text-secondary">
      <div className="flex flex-wrap gap-x-4 font-medium text-content">
        {budgets(session).map(([period, used, limit]) => (
          <span key={period}>
            近 {period}已用 {used} / {limit} 次
          </span>
        ))}
      </div>
      <p>
        全站串行 · 每次间隔{" "}
        {session.interval % 60 === 0
          ? session.interval / 60 + " 分钟"
          : session.interval + " 秒"}
      </p>
      {block && (
        <p className="mt-1 text-amber-700 dark:text-amber-400">
          {block}
          {session.enabled &&
            blocked !== "session" &&
            Date.parse(until) > Date.now() && (
              <>
                {" "}
                · 最早{" "}
                <time dateTime={until}>
                  {new Date(until).toLocaleString("zh-CN", { hour12: false })}
                </time>
              </>
            )}
        </p>
      )}
    </div>
  );
}

function quotaLabel(session, providerUntil) {
  if (!session.enabled) return "个人会话未启用";
  if (availability(session, providerUntil)) {
    return session.targets.some(firstBinding) &&
      !availability(session, providerUntil, true)
      ? "可首次绑定"
      : "查询暂停";
  }
  const remaining = budgets(session).map(([, used, limit]) => limit - used);
  return "可用 " + Math.min(...remaining) + " 次";
}

export function PrivateFilter({ session, providerUntil, selected, toggle }) {
  return (
    <button
      type="button"
      aria-pressed={selected}
      onClick={toggle}
      className="flex min-h-11 w-full items-center gap-2 border-b border-line px-4 py-1.5 text-sm text-link hover:bg-hover aria-pressed:bg-accent/10"
    >
      <Icon icon="lucide:lock-keyhole" size={16} />
      <span className="shrink-0 font-medium">
        需登录 {session.targets.length} 项
      </span>
      <span className="ml-auto min-w-0 truncate text-[13px] text-secondary">
        {selected ? "显示全部" : quotaLabel(session, providerUntil)}
      </span>
      <Icon icon={selected ? "lucide:x" : "lucide:chevron-right"} size={16} />
    </button>
  );
}

function ArchiveLink({ item, record = item }) {
  const status = item.kind === "status";
  const id = status ? record.postId : record.authorId;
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

export function PrivateList({ session, providerUntil, open }) {
  return (
    <>
      <div className="border-b border-line px-4 py-3">
        <h3 className="mb-1 font-bold">个人会话</h3>
        <Budget session={session} providerUntil={providerUntil} />
        <p className="mt-1 text-[13px] leading-5 text-secondary">
          仅手动查询，不会自动翻页。查询结果保存到全站归档，所有能访问本站的人都可查看。
        </p>
      </div>
      {session.targets.length === 0 ? (
        <p className="p-6 text-center text-sm text-secondary">
          暂无需要登录的任务
        </p>
      ) : (
        <ul>
          {session.targets.map((item) => (
            <li key={item.id} className="border-b border-line">
              <button
                type="button"
                className="flex w-full items-center gap-3 px-4 py-3 text-left hover:bg-hover"
                aria-label={
                  "查看" +
                  (item.kind === "timeline" ? "账号 " : "") +
                  name(item)
                }
                aria-haspopup="dialog"
                onClick={() => open(item.id)}
              >
                <span className="grid size-10 shrink-0 place-items-center rounded-full bg-surface">
                  <Icon
                    icon={
                      item.kind === "timeline"
                        ? "lucide:user-round"
                        : "lucide:message-square"
                    }
                    size={19}
                  />
                </span>
                <span className="min-w-0 flex-1 text-[13px] leading-5 wrap-anywhere text-secondary">
                  <b className="block text-[15px] text-content">{name(item)}</b>
                  <span>
                    {reason(item)} · 已存 {item.saved} 条
                  </span>
                  {firstBinding(item) && (
                    <span className="block text-link">首次绑定不计入额度</span>
                  )}
                  <span className="block">
                    {outcomes[item.lastResult] ?? "发现于"} ·{" "}
                    {dateLabel(item.lastAt ?? item.observedAt, true)}
                  </span>
                </span>
                <Icon icon="lucide:chevron-right" size={16} />
              </button>
              <div className="ml-[68px] empty:hidden">
                <ArchiveLink item={item} />
              </div>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

function Results({ item, data }) {
  const verified = data?.action === "profile" && data.result === "ok";
  return (
    <div role="status" className="mt-3 border-t border-line pt-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-x-2">
        <span>
          {data && (
            <b>
              {verified
                ? "账号已验证"
                : (outcomes[data.result] ?? "收到查询结果")}{" "}
              ·{" "}
            </b>
          )}
          本任务已存 {data?.saved ?? item.saved} 条
        </span>
        <ArchiveLink item={item} record={data ?? item} />
      </div>
      {verified && <p className="text-secondary">时间线需另行手动查询。</p>}
      {data?.more && (
        <p className="text-secondary">还有更多帖子，下一页需手动查询。</p>
      )}
    </div>
  );
}

function QueryReview({ item, cancel, confirm }) {
  const [accepted, setAccepted] = useState(false);
  return (
    <div
      className="mt-3 border-t border-line pt-3 text-sm"
      role="group"
      aria-label="确认个人会话查询"
    >
      <p className="font-bold wrap-anywhere">
        {actions[item.action]} · {name(item)}
      </p>
      <p className="mt-1 text-secondary">
        {item.action === "profile"
          ? "本次仅验证账号，不读取时间线。"
          : item.kind === "status"
            ? "本次仅查询这条帖子。"
            : "本次只查询一页，不会自动翻页。"}
        {firstBinding(item)
          ? "该账号首次绑定不计入额度。重试和翻页均计入额度。"
          : "使用个人会话，消耗 1 次额度。"}
      </p>
      <p className="mt-2 font-medium">
        查询结果与全站内容存入同一归档，所有能访问本站的人都可查看。媒体进入现有下载队列。
      </p>
      <label className="mt-1 flex min-h-11 cursor-pointer items-center gap-2">
        <input
          className="size-5 shrink-0 accent-accent"
          type="checkbox"
          checked={accepted}
          onChange={(e) => setAccepted(e.target.checked)}
        />
        我本人有权查看，并同意在本站共享
      </label>
      <div className="mt-2 flex flex-wrap justify-end gap-2">
        <button type="button" className={button} onClick={cancel}>
          取消
        </button>
        <button
          type="button"
          className={primary}
          disabled={!accepted}
          onClick={() => accepted && confirm()}
        >
          确认查询一次
        </button>
      </div>
    </div>
  );
}

export function PrivateDialog({
  item,
  session,
  providerUntil,
  close,
  refresh,
  onChange,
}) {
  const access = useRef(null);
  const pending = useRef(false);
  const [hasCode, setHasCode] = useState(false);
  const [busy, setBusy] = useState(false);
  const [review, setReview] = useState(null);
  const [sent, setSent] = useState(null);
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const binding = firstBinding(item);
  const reviewKey = binding ? "firstBinding" : item.action;
  const canQuery =
    hasCode &&
    !busy &&
    actions[item.action] &&
    !availability(session, providerUntil, binding) &&
    item.lastResult !== "running" &&
    sent !== session;
  const reviewing = canQuery && review === reviewKey;
  async function request() {
    const accessCode = access.current.value.trim();
    if (!accessCode || pending.current || !reviewing) return;
    pending.current = true;
    setBusy(true);
    setReview(null);
    setData(null);
    setError("");
    try {
      const { result, action, saved, more, authorId, postId } = await mutate(
        "/private-fx/query",
        "POST",
        {
          id: item.id,
          accessCode,
          action: item.action,
          confirm: true,
          ...(binding ? { freeBinding: true } : {}),
        },
      );
      setData({ result, action, saved, more, authorId, postId });
      if (result === "ok") onChange?.();
    } catch (e) {
      setError(
        e.message.includes(accessCode) ? "请求失败，请检查管理码。" : e.message,
      );
    } finally {
      pending.current = false;
      setBusy(false);
      setSent(session);
      refresh();
    }
  }
  return (
    <ArchiveDialog name="个人会话" close={close}>
      <p className="mb-1 font-bold wrap-anywhere">
        {name(item)} · {reason(item)}
      </p>
      <Budget
        session={session}
        providerUntil={providerUntil}
        binding={binding}
      />
      <Results item={item} data={data} />
      <label className="mt-4 block text-sm font-medium">
        本机管理码
        <input
          ref={access}
          type="password"
          autoComplete="off"
          spellCheck={false}
          className={field}
          disabled={busy || !!reviewing}
          onChange={(e) => {
            setHasCode(!!e.target.value.trim());
            setData(null);
            setError("");
          }}
        />
      </label>
      <details className="mt-1 text-[13px] leading-5 text-secondary">
        <summary className="w-fit py-1 hover:text-link">
          在哪里查看管理码？
        </summary>
        请在 WSL 本机查看{" "}
        <code className="wrap-anywhere">
          ~/projects/X-archieve-site/.state/private-fx/access-code.txt
        </code>
        。请勿输入 X 密码或 Cookie。关闭后清空管理码。
      </details>
      {reviewing ? (
        <QueryReview
          item={item}
          cancel={() => setReview(null)}
          confirm={request}
        />
      ) : (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-line pt-3">
          <span className="text-[13px] text-secondary">
            {binding ? "首次绑定不计入额度" : "在线查询 · 消耗 1 次额度"}
          </span>
          <button
            type="button"
            className={primary}
            disabled={!canQuery}
            onClick={() => {
              setError("");
              setData(null);
              setReview(reviewKey);
            }}
          >
            {busy || item.lastResult === "running"
              ? "正在查询…"
              : (actions[item.action] ?? "暂不可用")}
          </button>
        </div>
      )}
      {error && (
        <p role="alert" className="mt-3 text-sm wrap-anywhere text-danger">
          {error}
        </p>
      )}
    </ArchiveDialog>
  );
}
