"use client";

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

function availability(session, providerUntil) {
  if (!session.enabled) return "个人会话未启用";
  if (session.blocked === "session") return blocks.session;
  if (providerUntil) return blocks.provider;
  if (session.used >= session.limit) return "已用完 24 小时额度";
  if (session.hourlyUsed >= session.hourlyLimit) return "已用完 1 小时额度";
  if (session.blocked) return blocks[session.blocked] ?? "暂不可用";
  if (
    !(session.used < session.limit) ||
    (session.hourlyLimit != null && !(session.hourlyUsed < session.hourlyLimit))
  )
    return "额度暂不可用";
  if (Date.parse(session.nextAt) > Date.now()) return blocks.interval;
  return "";
}

function Budget({ session, providerUntil }) {
  const block = availability(session, providerUntil);
  const until =
    Date.parse(providerUntil) > (Date.parse(session.nextAt) || 0)
      ? providerUntil
      : session.nextAt;
  return (
    <div className="text-[13px] leading-5 tabular-nums text-secondary">
      {session.hourlyLimit != null && (
        <p className="font-medium text-content">
          近 1 小时已用 {session.hourlyUsed} / {session.hourlyLimit} 次
        </p>
      )}
      <p>
        <span className="font-medium text-content">
          近 24 小时已用 {session.used} / {session.limit} 次
        </span>
        {" · "}每次间隔{" "}
        {session.interval % 60 === 0
          ? session.interval / 60 + " 分钟"
          : session.interval + " 秒"}
      </p>
      {block && (
        <p className="mt-1 text-amber-700 dark:text-amber-400">
          {block}
          {session.enabled &&
            session.blocked !== "session" &&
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

export function PrivateFilter({ session, providerUntil, selected, toggle }) {
  const block = availability(session, providerUntil);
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
        {selected
          ? "显示全部"
          : !session.enabled
            ? "个人会话未启用"
            : block
              ? "查询暂停"
              : "可用 " +
                Math.min(
                  session.limit - session.used,
                  session.hourlyLimit == null
                    ? Infinity
                    : session.hourlyLimit - session.hourlyUsed,
                ) +
                " 次"}
      </span>
      <Icon icon={selected ? "lucide:x" : "lucide:chevron-right"} size={16} />
    </button>
  );
}

export function PrivateList({ session, providerUntil, open }) {
  return (
    <>
      <div className="border-b border-line px-4 py-3">
        <h3 className="mb-1 font-bold">个人会话</h3>
        <Budget session={session} providerUntil={providerUntil} />
        <p className="mt-1 text-[13px] leading-5 text-secondary">
          仅手动查询，不会自动翻页。查看本地存档不消耗额度。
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
                  <span className="block">
                    {outcomes[item.lastResult] ?? "发现于"} ·{" "}
                    {dateLabel(item.lastAt ?? item.observedAt, true)}
                  </span>
                </span>
                <Icon icon="lucide:chevron-right" size={16} />
              </button>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

function Results({ data }) {
  const profile = data.requested === "profile";
  return (
    <section
      aria-label="私有记录"
      className="mt-4 border-t border-line pt-3 text-sm"
    >
      <h3 className="font-bold">
        {data.requested
          ? profile && data.result === "ok"
            ? "账号已验证"
            : (outcomes[data.result] ?? "收到查询结果")
          : "本地存档"}{" "}
        · 已存 {data.saved} 条
      </h3>
      {profile && data.result === "ok" && (
        <p className="mt-1 text-secondary">时间线需在冷却后另行查询。</p>
      )}
      {data.more && (
        <p className="mt-1 text-secondary">还有更多帖子，下一页需手动查询。</p>
      )}
      {!profile && !data.posts.length && (
        <p className="mt-2 text-secondary">暂无可显示的帖子。</p>
      )}
      <div className="divide-y divide-line">
        {data.posts.map((post) => (
          <article key={post.id} className="space-y-1 py-3 wrap-anywhere">
            <header className="flex flex-wrap items-baseline gap-x-2">
              <b>@{post.handle}</b>
              {post.createdAt && (
                <time
                  className="text-xs text-secondary"
                  dateTime={post.createdAt}
                >
                  {dateLabel(post.createdAt, true)}
                </time>
              )}
            </header>
            <p className="whitespace-pre-wrap" dir="auto">
              {post.text}
            </p>
            {(post.photos > 0 || post.videos > 0) && (
              <p className="text-[13px] text-secondary">
                {[
                  post.photos > 0 && post.photos + " 张图片",
                  post.videos > 0 && post.videos + " 段视频",
                ]
                  .filter(Boolean)
                  .join(" · ")}
              </p>
            )}
          </article>
        ))}
      </div>
    </section>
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
        使用个人会话，消耗 1 次额度。结果保存到私有记录。
      </p>
      <label className="mt-1 flex min-h-11 cursor-pointer items-center gap-2">
        <input
          className="size-5 shrink-0 accent-accent"
          type="checkbox"
          checked={accepted}
          onChange={(e) => setAccepted(e.target.checked)}
        />
        我有权查看，确认使用个人会话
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
}) {
  const access = useRef(null);
  const pending = useRef(false);
  const [hasCode, setHasCode] = useState(false);
  const [busy, setBusy] = useState(null);
  const [review, setReview] = useState(null);
  const [sent, setSent] = useState(null);
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const canQuery =
    hasCode &&
    !busy &&
    actions[item.action] &&
    !availability(session, providerUntil) &&
    item.lastResult !== "running" &&
    sent !== session;
  const reviewing = canQuery && review === item.action;
  async function request(query) {
    const accessCode = access.current.value.trim();
    if (!accessCode || pending.current || (query ? !reviewing : !item.saved))
      return;
    pending.current = true;
    setBusy(query ? "query" : "read");
    setReview(null);
    setData(null);
    setError("");
    try {
      const body = { id: item.id, accessCode };
      const response = query
        ? await mutate("/private-fx/query", "POST", {
            ...body,
            action: item.action,
            confirm: true,
          })
        : await mutate("/private-fx/read", "POST", body);
      setData({ ...response, requested: query ? item.action : null });
    } catch (e) {
      setError(
        e.message.includes(accessCode) ? "请求失败，请检查管理码。" : e.message,
      );
    } finally {
      pending.current = false;
      setBusy(null);
      if (query) setSent(session);
      refresh();
    }
  }
  return (
    <ArchiveDialog name="个人会话" close={close}>
      <p className="mb-1 font-bold wrap-anywhere">
        {name(item)} · {reason(item)}
      </p>
      <Budget session={session} providerUntil={providerUntil} />
      <label className="mt-4 block text-sm font-medium">
        本机管理码
        <input
          ref={access}
          type="password"
          autoComplete="off"
          spellCheck={false}
          className={field}
          disabled={!!busy || !!reviewing}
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
        。请勿输入 X 密码或 Cookie。关闭后清空管理码和正文。
      </details>
      <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
        <span className="text-[13px] text-secondary">
          已存 {item.saved} 条 · 不消耗额度
        </span>
        <button
          type="button"
          className={button}
          disabled={!hasCode || !!busy || !!reviewing || !item.saved}
          onClick={() => request(false)}
        >
          {busy === "read" ? "正在读取…" : "读取本地存档"}
        </button>
      </div>
      {reviewing ? (
        <QueryReview
          item={item}
          cancel={() => setReview(null)}
          confirm={() => request(true)}
        />
      ) : (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-line pt-3">
          <span className="text-[13px] text-secondary">
            在线查询 · 消耗 1 次额度
          </span>
          <button
            type="button"
            className={primary}
            disabled={!canQuery}
            onClick={() => {
              setError("");
              setData(null);
              setReview(item.action);
            }}
          >
            {busy === "query" || item.lastResult === "running"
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
      {data && <Results data={data} />}
    </ArchiveDialog>
  );
}
