"use client";

import { useRef, useState } from "react";
import { ArchiveDialog } from "./ArchiveDialog";
import { dateLabel, mutate } from "./client";
import Icon from "./Icon";
import { button, field } from "./styles";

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
  quota: "已用完 24 小时额度",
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
  if (session.blocked) return blocks[session.blocked] ?? "暂不可用";
  if (!(session.used < session.limit)) return blocks.quota;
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
                · 最早 <time dateTime={until}>{dateLabel(until, true)}</time>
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
              : "剩余 " + (session.limit - session.used) + " 次"}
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
  return (
    <section
      aria-label="私有记录"
      className="mt-4 border-t border-line pt-3 text-sm"
    >
      <h3 className="font-bold">本地存档 · 已存 {data.saved} 条</h3>
      {!data.posts.length && (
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

export function PrivateDialog({ item, session, providerUntil, close }) {
  const access = useRef(null);
  const pending = useRef(false);
  const [hasCode, setHasCode] = useState(false);
  const [busy, setBusy] = useState(false);
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  async function read() {
    const accessCode = access.current.value.trim();
    if (!accessCode || pending.current || !item.saved) return;
    pending.current = true;
    setBusy(true);
    setData(null);
    setError("");
    try {
      setData(
        await mutate("/private-fx/read", "POST", { id: item.id, accessCode }),
      );
    } catch (e) {
      setError(
        e.message.includes(accessCode) ? "请求失败，请检查管理码。" : e.message,
      );
    } finally {
      pending.current = false;
      setBusy(false);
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
          disabled={busy}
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
          disabled={!hasCode || busy || !item.saved}
          onClick={read}
        >
          {busy ? "正在读取…" : "读取本地存档"}
        </button>
      </div>
      {error && (
        <p role="alert" className="mt-3 text-sm wrap-anywhere text-danger">
          {error}
        </p>
      )}
      {data && <Results data={data} />}
    </ArchiveDialog>
  );
}
