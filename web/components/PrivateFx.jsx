"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { ArchiveDialog } from "./ArchiveDialog";
import { dateLabel } from "./client";
import Icon from "./Icon";
import { AuthorName, Avatar } from "./Shared";
import { button, field, primary } from "./styles";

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

const runLabels = {
  queued: "已排队",
  running: "正在归档",
  waiting: "等待中",
  done: "已完成",
  stopped: "已停止",
  failed: "已暂停，请重新确认",
};
const isActive = (item) =>
  ["queued", "running", "waiting"].includes(item.run?.state);

async function managerRequest(path, body, signal) {
  const response = await fetch("/api/private-fx/" + path, {
    cache: "no-store",
    redirect: "error",
    signal,
    ...(body
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }
      : {}),
  });
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const message =
      path === "login"
        ? "登录失败，请检查本机管理码后重试。"
        : response.status === 401
          ? "登录已失效，请重新登录。"
          : typeof data?.error === "string"
            ? data.error
            : "管理服务暂不可用，请稍后重试。";
    throw Object.assign(new Error(message), { status: response.status });
  }
  return data;
}

export function usePrivateAccess(panel, session, refresh) {
  const [account, setAccount] = useState(null);
  const [error, setError] = useState("");
  const [pending, setPending] = useState("");
  const [submitted, setSubmitted] = useState(null);
  const [revision, setRevision] = useState(0);
  const lock = useRef(false);
  const checking = useRef(null);
  const supported = session?.enabled && session.activeId !== undefined;
  const scope = supported ? panel : null;
  const retry = () => setRevision((n) => n + 1);

  useEffect(() => {
    setError("");
    setAccount(null);
    if (!scope) return;
    const controller = new AbortController();
    checking.current = controller;
    if (!lock.current) {
      managerRequest("session", undefined, controller.signal).then(
        (data) => {
          if (!controller.signal.aborted) setAccount(data);
        },
        (error) => {
          if (controller.signal.aborted) return;
          if (error.status === 401) setAccount({ authenticated: false });
          setError(error.status === 401 ? error.message : "无法核对登录状态。");
        },
      );
    }
    const visible = () => {
      if (!document.hidden && !lock.current) retry();
    };
    document.addEventListener("visibilitychange", visible);
    return () => {
      controller.abort();
      document.removeEventListener("visibilitychange", visible);
    };
  }, [scope, revision]);

  useEffect(() => {
    if (!account?.authenticated || !account.expiresAt) return;
    const timer = setTimeout(
      () => {
        setAccount({ authenticated: false });
        setError("登录已过期，请重新登录。");
      },
      Math.min(
        2147483647,
        Math.max(0, Date.parse(account.expiresAt) - Date.now()),
      ),
    );
    return () => clearTimeout(timer);
  }, [account]);

  async function send(path, body) {
    if (lock.current || (path !== "login" && !account?.authenticated)) return;
    lock.current = true;
    const origin = checking.current;
    origin?.abort();
    setPending(path);
    setError("");
    try {
      const result = await managerRequest(path, body);
      if (path === "login" || path === "logout") setAccount(result);
      else setSubmitted(session);
    } catch (e) {
      if (e.status === 401) setAccount({ authenticated: false });
      setError(e.status ? e.message : "请求未确认，请先刷新查看任务状态。");
    } finally {
      lock.current = false;
      setPending("");
      if (checking.current !== origin) retry();
      if (path !== "login") refresh();
    }
  }
  return {
    account,
    error,
    pending,
    submitted: submitted === session,
    send,
    retry,
    supported,
  };
}

function Manager({ auth }) {
  const input = useRef(null);
  const [filled, setFilled] = useState(false);
  if (!auth?.supported) return null;
  const { account, pending, send, error } = auth;
  return (
    <div className="mt-3 border-t border-line pt-3 text-[13px] leading-5 text-secondary">
      {account?.authenticated ? (
        <>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span>
              已登录
              {account.expiresAt && (
                <> · 有效至 {dateLabel(account.expiresAt, true)}</>
              )}
            </span>
            <button
              type="button"
              className={button}
              disabled={!!pending}
              onClick={() => send("logout", {})}
            >
              退出登录
            </button>
          </div>
          <p className="mt-1">退出会停止本浏览器授权的未完成任务。</p>
        </>
      ) : account ? (
        <>
          <label className="block font-medium text-content">
            本机管理码
            <input
              ref={input}
              type="password"
              autoComplete="off"
              spellCheck={false}
              className={field}
              disabled={!!pending}
              onChange={(e) => setFilled(!!e.target.value.trim())}
            />
          </label>
          <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
            <span>登录后 24 小时内免输管理码</span>
            <button
              type="button"
              className={button}
              disabled={!!pending || !filled}
              onClick={() => {
                const accessCode = input.current.value.trim();
                if (!accessCode) return;
                input.current.value = "";
                setFilled(false);
                send("login", { accessCode });
              }}
            >
              {pending === "login" ? "登录中…" : "登录"}
            </button>
          </div>
          <details className="mt-1">
            <summary className="w-fit py-1 hover:text-link">
              在哪里查看管理码？
            </summary>
            在 WSL 本机查看{" "}
            <code className="wrap-anywhere">
              ~/projects/X-archieve-site/.state/private-fx/access-code.txt
            </code>
            。请勿输入 X 密码或 Cookie。
          </details>
        </>
      ) : error ? (
        <button type="button" className={button} onClick={auth.retry}>
          重试
        </button>
      ) : (
        <p>正在核对登录状态…</p>
      )}
      {error && (
        <p role="alert" className="mt-2 text-sm wrap-anywhere text-danger">
          {error}
        </p>
      )}
    </div>
  );
}

function TargetIdentity({ item, children }) {
  const { author } = item;
  const post = item.kind === "status";
  const handle = author?.handle || (!post && item.target);
  const username = handle ? "@" + handle : "";
  const title = author?.name || username || name(item);
  return (
    <>
      {author || !post ? (
        <Avatar author={author ?? { handle }} />
      ) : (
        <span className="grid size-10 shrink-0 place-items-center rounded-full bg-surface text-content">
          <Icon icon="lucide:message-square" size={19} />
        </span>
      )}
      <span className="min-w-0 flex-1 text-[13px] leading-5 wrap-anywhere text-secondary">
        <span className="flex flex-wrap items-baseline gap-x-1.5 text-[15px]">
          <b className="min-w-0 truncate text-content" title={title}>
            <AuthorName author={author}>{title}</AuthorName>
          </b>
          {username && username !== title && <span>{username}</span>}
        </span>
        {post && title !== name(item) && (
          <span className="block">{name(item)}</span>
        )}
        {children}
      </span>
    </>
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

function RunProgress({ item, session, providerUntil, compact }) {
  const { run } = item;
  const { blocked, nextAt } = cooldown(session, firstBinding(item));
  const waiting = run.state === "queued" || run.state === "waiting";
  const automatic =
    waiting &&
    session.enabled &&
    !providerUntil &&
    (!blocked || ["interval", "quota", "busy"].includes(blocked));
  const when =
    Date.parse(nextAt) > (Date.parse(run.nextAt) || 0) ? nextAt : run.nextAt;
  const tone =
    run.state === "failed"
      ? "text-amber-700 dark:text-amber-400"
      : isActive(item)
        ? "text-link"
        : "text-content";
  return (
    <span className="block text-[13px] leading-5 tabular-nums text-secondary">
      <span className={"font-semibold " + tone}>
        {runLabels[run.state] ?? "进度更新中"}
      </span>
      {compact && (
        <>
          {" "}
          · <span className="whitespace-nowrap">已存 {item.saved} 条</span>
        </>
      )}
      {" · "}
      <span className="whitespace-nowrap">{run.requests} 次请求</span>
      {item.kind !== "status" && (
        <>
          {" "}
          · <span className="whitespace-nowrap">{run.pages} 页</span>
        </>
      )}
      {run.message && (
        <span className="block wrap-anywhere">{run.message}</span>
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
            {run.requests > 0 ? "自动继续" : "自动开始"}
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

function Budget({ session, providerUntil, item }) {
  const binding = item && firstBinding(item);
  const block = availability(session, providerUntil, binding);
  const { blocked, nextAt } = cooldown(session, binding);
  const until =
    Date.parse(providerUntil) > (Date.parse(nextAt) || 0)
      ? providerUntil
      : nextAt;
  const running = item ? isActive(item) : !!session.activeId;
  const showReason =
    block &&
    !(
      running &&
      ["busy", "interval", "quota"].includes(blocked) &&
      !providerUntil
    );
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
            Date.parse(until) > Date.now() && (
              <>
                {" "}
                ·{" "}
                <span className="inline-block">
                  {blocked === "rate" || providerUntil
                    ? "最早确认"
                    : "预计恢复"}{" "}
                  <LocalTime at={until} />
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
  if (availability(session, providerUntil)) {
    return session.targets.some(firstBinding) &&
      !availability(session, providerUntil, true)
      ? "可首次绑定"
      : !providerUntil && ["quota", "interval"].includes(session.blocked)
        ? "可排队等待"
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

export function PrivateList({ session, providerUntil, open, auth }) {
  return (
    <>
      <div className="border-b border-line px-4 py-3">
        <h3 className="mb-1 font-bold">个人会话</h3>
        <Budget session={session} providerUntil={providerUntil} />
        <p className="mt-1 text-[13px] leading-5 text-secondary">
          每个账号确认一次，后台自动翻页。查询结果存入全站归档，所有能访问本站的人都可查看。
        </p>
        <Manager auth={auth} />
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
                className="flex w-full items-start gap-3 px-4 pt-3 pb-1 text-left hover:bg-hover"
                aria-label={
                  "查看" +
                  (item.kind === "timeline" ? "账号 " : "") +
                  name(item)
                }
                aria-description={item.author?.name}
                aria-haspopup="dialog"
                onClick={() => open(item.id)}
              >
                <TargetIdentity item={item}>
                  {!item.run && (
                    <span>
                      {!item.author && reason(item) + " · "}已存 {item.saved} 条
                    </span>
                  )}
                  {firstBinding(item) && (
                    <span className="block text-link">首次绑定不计入额度</span>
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
                </TargetIdentity>
                <span className="mt-2 shrink-0 text-secondary">
                  <Icon icon="lucide:chevron-right" size={16} />
                </span>
              </button>
              <div className="ml-[68px] empty:h-2">
                <ArchiveLink item={item} />
              </div>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

function RunReview({ session, item, auth, providerUntil }) {
  const binding = firstBinding(item);
  const other = !!session.activeId && session.activeId !== item.id;
  const { blocked } = cooldown(session, binding);
  const waiting = !!availability(session, providerUntil, binding);
  const mayWait =
    (!blocked || blocked === "interval" || blocked === "quota") &&
    !providerUntil;
  const action = ["profile", "timeline", "next", "status"].includes(
    item.action,
  );
  const disabled =
    !auth.account?.authenticated ||
    !!auth.pending ||
    auth.submitted ||
    other ||
    !action ||
    (waiting && !mayWait);
  return (
    <div className="mt-3 border-t border-line pt-3 text-sm">
      <p>
        {item.action === "status" ? (
          "仅查询这条帖子，计入 1 次额度。"
        ) : (
          <>
            {item.action === "profile" &&
              (binding
                ? "首次绑定不计入额度，重试计入额度。"
                : "本次验证计入 1 次额度。")}
            {item.action === "next" ? "从下一页继续，" : "从时间线首页开始，"}
            后台自动翻页直到结束，每页计入 1 次额度。
          </>
        )}
        关闭页面不影响任务。
      </p>
      <p className="mt-2 font-medium">
        确定即表示你有权查看并同意存入全站归档，所有能访问本站的人都可查看。媒体进入现有下载队列。
      </p>
      <div className="mt-3 flex items-center justify-between gap-3">
        <span className="text-[13px] text-secondary">
          {other
            ? "已有任务，请等待完成。"
            : waiting && mayWait
              ? "确定后排队等待，恢复后自动开始。"
              : waiting
                ? "恢复后请重新确认。"
                : "全站同时只运行一个任务。"}
        </span>
        <button
          className={primary + " shrink-0"}
          type="button"
          disabled={disabled}
          onClick={() =>
            auth.send("run", {
              id: item.id,
              action: item.action,
              confirm: true,
              ...(binding ? { freeBinding: true } : {}),
            })
          }
        >
          {auth.pending === "run" || auth.submitted ? "正在提交…" : "确定"}
        </button>
      </div>
    </div>
  );
}

export function PrivateDialog({ item, session, providerUntil, close, auth }) {
  const active = session.activeId === item.id || isActive(item);
  return (
    <ArchiveDialog name="个人会话" close={close}>
      <div className="mb-3 flex items-center gap-3">
        <TargetIdentity item={item}>
          {!item.author && <span>{reason(item)}</span>}
        </TargetIdentity>
      </div>
      <Budget session={session} providerUntil={providerUntil} item={item} />
      <div role="status" className="mt-3 border-t border-line pt-3 text-sm">
        <div className="flex flex-wrap items-center justify-between gap-x-2">
          <span>本任务已存 {item.saved} 条</span>
          <ArchiveLink item={item} />
        </div>
        {item.run && (
          <RunProgress
            item={item}
            session={session}
            providerUntil={providerUntil}
          />
        )}
      </div>
      <Manager auth={auth} />
      {auth.supported &&
        (active ? (
          <div className="mt-3 flex items-center justify-between gap-2 border-t border-line pt-3">
            <span className="text-sm text-secondary">关闭页面不影响任务。</span>
            <button
              type="button"
              className={button + " shrink-0"}
              disabled={
                !auth.account?.authenticated || !!auth.pending || auth.submitted
              }
              onClick={() => auth.send("stop", { id: item.id })}
            >
              停止任务
            </button>
          </div>
        ) : (
          <RunReview
            item={item}
            auth={auth}
            session={session}
            providerUntil={providerUntil}
          />
        ))}
    </ArchiveDialog>
  );
}
