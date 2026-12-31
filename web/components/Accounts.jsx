"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useLayoutEffect, useState } from "react";
import { dateLabel, mutate, useResource } from "./client";
import { useSession } from "./SessionGate";
import { AccountAvatar, AccountLabel } from "./AccountIdentity";
import { ArchiveDialog } from "./ArchiveDialog";
import { useViewState } from "./useViewMemory";
import { switchTab } from "./reading-position";
import { Composer } from "./Navigation";
import { AuthorIdentity, ErrorBox, Loading } from "./Shared";
import Icon from "./Icon";
import { button, iconButton, primary, textButton } from "./styles";

const permissions = [
  ["canCaptureAccount", "抓取账号", "提交账号主页并关联已有归档"],
  ["canCapturePost", "抓取帖子", "提交单条帖子链接"],
  ["canExport", "生成离线包", "仅导出自己的可见归档，有效期内复用已有包"],
  ["canDeletePost", "删除帖子", "仅从该用户的个人归档移除帖子"],
  ["canDeleteMedia", "删除媒体", "仅从该用户的个人归档移除媒体"],
  ["canViewProtected", "查看受保护归档", "仅限已关联的受保护账号和帖子"],
];

function revealCurrent(node) {
  if (node?.offsetWidth) node.scrollIntoView({ block: "nearest" });
}

function Directory({ id, revision, refresh }) {
  const router = useRouter();
  const { data, error } = useResource("/auth/users", revision, true);
  // Keep the search in this history entry. Usernames stay out of the URL and storage.
  const [filter, setFilter] = useViewState("user-search", "");
  const [pendingOnly, setPendingOnly] = useViewState("user-pending", false);
  const pending = data?.pendingCounts ?? {};
  const search = filter.trim().toLowerCase();
  const matches = data?.users.filter((u) =>
    (!pendingOnly || pending[u.id]) && u.username.toLowerCase().includes(search),
  );
  const waiting = Object.values(pending).reduce((sum, count) => sum + count, 0);
  return (
    <section aria-label="站点用户" className={
      "min-w-0 min-[920px]:flex min-[920px]:h-dvh min-[920px]:flex-col min-[920px]:border-r min-[920px]:border-line" +
      (id ? " max-[919px]:hidden" : "")
    }>
      <div className="px-4 pt-2 pb-3">
        <div className="mb-2 hidden items-center justify-between min-[920px]:flex">
          <h1 className="text-xl font-extrabold">用户管理</h1>
          <button className={iconButton} onClick={refresh} aria-label="刷新用户列表">
            <Icon icon="lucide:refresh-cw" size={17} />
          </button>
        </div>
        <label className="flex min-h-11 items-center gap-2 rounded-full bg-surface px-3 text-secondary focus-within:text-link focus-within:ring-1 focus-within:ring-accent">
          <Icon icon="lucide:search" size={18} />
          <input type="search" aria-label="查找用户" placeholder="查找用户名" autoComplete="off"
            value={filter} onChange={(e) => setFilter(e.target.value)}
            className="min-h-11 min-w-0 grow bg-transparent text-base text-content outline-none" />
        </label>
        <div className="mt-2 flex min-h-10 items-center justify-between gap-2 text-sm">
          <span className="text-secondary" role="status">{data && matches.length + " 位用户"}</span>
          <button type="button" aria-pressed={pendingOnly} onClick={() => setPendingOnly(!pendingOnly)}
            className="min-h-10 rounded-full px-3 font-medium hover:bg-hover aria-pressed:bg-accent/10 aria-pressed:text-link">
            待审批 {waiting}
          </button>
          <button className={iconButton + " min-[920px]:hidden"} onClick={refresh} aria-label="刷新用户列表">
            <Icon icon="lucide:refresh-cw" size={17} />
          </button>
        </div>
      </div>
      {error ? <ErrorBox text={error} retry={refresh} /> : !data ? <Loading /> :
        matches.length ? (
          <ul className="space-y-1 px-2 pb-3 min-[920px]:overflow-y-auto min-[920px]:overscroll-contain">
            {matches.map((user) => {
              const href = "/users/" + user.id;
              const active = String(user.id) === id;
              return (
                <li key={user.id} className="relative">
                  <span className="pointer-events-none absolute top-1/2 left-3 -translate-y-1/2">
                    <AccountAvatar account={user} linked />
                  </span>
                  <Link href={href} prefetch={false} aria-label={"管理用户 " + user.username}
                    aria-current={active ? "page" : undefined}
                    ref={active ? revealCurrent : undefined}
                    onNavigate={(e) => {
                      e.preventDefault();
                      switchTab(router, href, false, "users");
                    }}
                    className="flex items-center gap-3 rounded-xl py-2.5 pr-3 pl-16 hover:bg-hover aria-[current=page]:bg-content/[.07] motion-safe:transition-colors">
                    <AccountLabel account={user} pending={pending[user.id]} />
                    <Icon icon="lucide:chevron-right" size={17} className="shrink-0 text-secondary" />
                  </Link>
                </li>
              );
            })}
          </ul>
        ) : <p className="px-4 py-8 text-center text-secondary">没有匹配的用户</p>}
    </section>
  );
}

function UserRole({ target, disabled, change }) {
  const { user: actor } = useSession();
  const [confirming, setConfirming] = useState(false);
  const promote = target.role === "user";
  const label = promote ? "设为管理员" : "设为普通用户";
  if (actor.id === target.id)
    return <p className="px-5 pt-4 text-sm text-secondary">不能更改自己的用户类型</p>;
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 px-5 py-3">
      <span className="font-medium">用户类型</span>
      <button type="button" className={button} disabled={disabled} onClick={() => setConfirming(true)}>
        {label}
      </button>
      {confirming && (
        <ArchiveDialog name="确认更改用户类型" close={() => setConfirming(false)}>
          <p className="break-all">将 <strong>{target.username}</strong> {label}？</p>
          <p className="mt-2 text-sm leading-6 text-secondary">
            {promote
              ? "该账号将能查看受保护归档、管理全站用户、抓取任务和删除全站内容。"
              : "该账号将失去管理员权限，恢复原有的单项授权。"}
            该账号在所有设备上都需要重新登录。
          </p>
          <div className="mt-5 flex flex-wrap justify-end gap-2">
            <button type="button" className={button} onClick={() => setConfirming(false)}>取消</button>
            <button type="button" className={primary} disabled={disabled} onClick={() => {
              setConfirming(false);
              change({ adminId: actor.id, username: target.username, role: promote ? "admin" : "user" });
            }}>确认{label}</button>
          </div>
        </ArchiveDialog>
      )}
    </div>
  );
}

function Permissions({ initial, disabled, busy, setBusy, refresh }) {
  const [user, setUser] = useState(initial);
  const [error, setError] = useState("");
  async function save(name) {
    if (disabled) return;
    setBusy(true);
    setError("");
    try {
      const result = await mutate("/auth/users/" + user.id, "PATCH", { [name]: !user[name] });
      setUser(result.user);
      if (name === "canViewProtected") refresh();
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }
  if (user.role === "admin")
    return <p className="px-5 py-4 text-sm text-secondary">管理员拥有全部权限，无法在此修改。</p>;
  return (
    <div role="group" aria-label={user.username} className="py-3">
      <div className="flex items-center justify-between px-5 pb-2">
        <h3 className="text-lg font-bold">归档权限</h3>
        <span className="text-sm text-secondary" role="status">{busy ? "正在保存…" : "单项自动保存"}</span>
      </div>
      {error && <ErrorBox text={error} />}
      {permissions.map(([name, label, description]) => (
        <button key={name} type="button" role="switch" aria-label={label} aria-checked={!!user[name]}
          aria-describedby={"hint-" + name} disabled={disabled} onClick={() => save(name)}
          className="group flex min-h-14 w-full items-center justify-between gap-3 px-5 py-2.5 text-left hover:bg-hover disabled:opacity-65">
          <span>
            <span className="block font-medium">{label}</span>
            <span className="block text-[13px] text-secondary" id={"hint-" + name}>{description}</span>
          </span>
          <span className="flex h-[22px] w-9 shrink-0 items-center rounded-full bg-secondary p-[3px] group-aria-checked:bg-accent">
            <span className="size-4 rounded-full bg-white shadow-sm group-aria-checked:translate-x-[14px] motion-safe:transition-transform" />
          </span>
        </button>
      ))}
    </div>
  );
}

function UserDetails({ id, revision, refresh }) {
  const router = useRouter();
  const detail = useResource("/auth/users/" + id, revision, true);
  const [deciding, setDeciding] = useState(false);
  const [saving, setSaving] = useState(false);
  const disabled = deciding || saving;
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const data = detail.data;
  async function update(path, method, body) {
    if (disabled) return;
    setDeciding(true);
    setError("");
    setMessage("");
    try {
      const result = await mutate(path, method, body);
      setMessage(result.message || (method === "PATCH" ? "用户类型已更新，该用户需要重新登录。" : "审批结果已保存。"));
    } catch (e) {
      setError(e.message);
    } finally {
      // Re-read this user's role, grants and bindings even after a conflict.
      refresh();
    }
  }
  useEffect(() => {
    setDeciding(false);
  }, [data, detail.error]);
  function review(requestId, approve) {
    return update("/personal/bindings", "POST", { id: requestId, approve });
  }
  return (
    <section aria-label="用户详情" className="min-w-0 min-[920px]:h-dvh min-[920px]:overflow-y-auto min-[920px]:overscroll-contain">
      <header className="sticky top-0 z-10 grid h-14 grid-cols-[1fr_auto_1fr] items-center bg-canvas/95 px-2 backdrop-blur">
        <Link href="/users" aria-label="返回用户列表" className={iconButton}
          onNavigate={(e) => {
            e.preventDefault();
            switchTab(router, "/users", true, "users");
          }}>
          <Icon icon="lucide:chevron-left" />
        </Link>
        <h2 className="text-[17px] font-extrabold">用户详情</h2>
        <Link href="/?collection=all" aria-label="关闭用户管理" className={iconButton + " justify-self-end"}>
          <Icon icon="lucide:x" />
        </Link>
      </header>
      {detail.error ? <ErrorBox text={detail.error} retry={refresh} /> :
        !data ? <Loading /> : (
          <>
            <div className="flex flex-wrap items-center gap-3 border-b border-line px-5 py-4">
              <AccountAvatar account={data.user} linked />
              <AccountLabel account={data.user} />
              {data.createdAt && <span className="text-[13px] text-secondary">{dateLabel(data.createdAt)} 注册</span>}
            </div>
            <UserRole target={data.user} disabled={disabled}
              change={(body) => update("/auth/users/" + id + "/role", "PATCH", body)} />
            {error && <ErrorBox text={error} />}
            {message && <p role="status" className="px-5 py-2 text-sm text-link">{message}</p>}
            <Permissions key={data.user.role} initial={data.user}
              disabled={disabled} busy={saving} setBusy={setSaving} refresh={refresh} />
            <section className="border-t border-line py-4" aria-label="绑定申请">
              <h3 className="px-5 text-lg font-bold">X 账号绑定申请</h3>
              <p className="px-5 pt-1 pb-2 text-[13px] leading-5 text-secondary">
                批准后会为该用户关联或抓取指定账号，不会授予其他抓取权限。绑定不证明账号所有权。
              </p>
              {data.bindings.length ? (
                <ul className="divide-y divide-line">
                  {data.bindings.map((item) => (
                    <li key={item.id} className="flex flex-wrap items-center gap-2 px-5 py-3">
                      <div className="min-w-0 grow">
                        <strong className="block break-all">@{item.handle}</strong>
                        {item.requestedAt && <span className="text-[13px] text-secondary">{dateLabel(item.requestedAt, true)} 申请</span>}
                      </div>
                      {item.state === "pending" ? (
                        <div className="flex gap-2">
                          <button className={button} disabled={disabled} onClick={() => review(item.id, false)}
                            aria-label={"拒绝绑定 @" + item.handle}>拒绝</button>
                          <button className={primary} disabled={disabled} onClick={() => review(item.id, true)}
                            aria-label={"批准绑定 @" + item.handle}>批准</button>
                        </div>
                      ) : (
                        <span className="text-sm text-secondary" title={item.decidedAt && dateLabel(item.decidedAt, true)}>
                          {item.state === "approved" ? "已批准" : "已拒绝"}
                        </span>
                      )}
                    </li>
                  ))}
                </ul>
              ) : <p className="px-5 py-4 text-sm text-secondary">暂无绑定申请</p>}
            </section>
          </>
        )}
    </section>
  );
}

export function Users({ id }) {
  const { user } = useSession();
  const [version, reload] = useState(0);
  // Settings can change this viewer's identity while the directory stays open.
  const revision = [version, user.xProfile];
  const refresh = () => reload((n) => n + 1);
  return (
    <div className="min-[920px]:grid min-[920px]:grid-cols-[280px_minmax(0,1fr)]">
      <Directory {...{ id, revision, refresh }} />
      {id ? <UserDetails key={id} id={id} revision={revision} refresh={refresh} /> : (
        <div className="hidden h-dvh items-center justify-center px-5 min-[920px]:flex">
          <div className="max-w-72">
            <h2 className="text-3xl font-extrabold">选择用户</h2>
            <p className="mt-2 leading-6 text-secondary">查看该用户的归档权限，处理 X 账号绑定申请。</p>
          </div>
        </div>
      )}
    </div>
  );
}

export function MyCaptures({ revision, done }) {
  const { user, capture } = useSession();
  const [version, reload] = useState(0);
  const scope = [user.id, user.role, Number(!!user.canViewProtected)].join(".");
  const [last, remember] = useViewState("my-captures." + scope, null);
  const { data: fresh, error } = useResource("/mine", revision + version, true);
  const data = fresh ?? (error ? null : last);
  useLayoutEffect(() => {
    if (fresh || error) remember(fresh ?? null);
  }, [fresh, error, remember]);
  const refresh = () => reload((n) => n + 1);
  useEffect(() => {
    const resume = () => { if (!document.hidden) refresh(); };
    const timer = data?.items.some((item) => item.state === "pending")
      ? setTimeout(resume, 8000) : null;
    window.addEventListener("online", resume);
    document.addEventListener("visibilitychange", resume);
    return () => {
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", resume);
      window.removeEventListener("online", resume);
    };
  }, [data]);
  return (
    <>
      {capture ? (
        <Composer embedded done={done} />
      ) : (
        <p className="border-b border-line px-4 py-4 text-sm text-secondary">
          当前账号未开通抓取权限。你仍可
          <Link href="/account-import" className={textButton}>
            绑定 X 账号并导入自己的数据
          </Link>
          。
        </p>
      )}
      <div className="flex items-center justify-between border-b border-line px-4 py-2">
        <h2 className="text-lg font-bold">我的归档请求</h2>
        <button
          className={iconButton}
          aria-label="刷新我的抓取"
          onClick={refresh}
        >
          <Icon icon="lucide:refresh-cw" size={17} />
        </button>
      </div>
      {error ? (
        <ErrorBox text={error} retry={refresh} />
      ) : !data ? (
        <Loading />
      ) : data.items.length ? (
        <ul className="divide-y divide-line border-b border-line">
          {data.items.map(({ kind, target, state, uid, author }) => {
            const account = kind === "handle";
            const label = account ? "@" + target : "帖子 " + target;
            const href = account
              ? uid && "/authors/" + encodeURIComponent(uid)
              : "/posts/" + encodeURIComponent(target);
            return (
              <li
                key={kind + ":" + target}
                className="flex items-center gap-3 px-4 py-3"
              >
                {account || (author && state === "linked") ? (
                  <AuthorIdentity
                    author={state === "linked" ? author : null}
                    handle={account ? target : undefined}
                    href={
                      state === "linked" && uid
                        ? "/authors/" + encodeURIComponent(uid)
                        : undefined
                    }
                  >
                    {!account && (
                      <Link
                        prefetch={false}
                        className="text-sm text-link hover:underline"
                        href={href}
                      >
                        {label}
                      </Link>
                    )}
                  </AuthorIdentity>
                ) : (
                  <>
                    <span className="grid size-10 shrink-0 place-items-center rounded-full bg-surface text-secondary">
                      <Icon icon="lucide:file-text" />
                    </span>
                    <div className="min-w-0 flex-1 break-all font-semibold">
                      {state === "linked" && href ? (
                        <Link className="hover:underline" href={href}>
                          {label}
                        </Link>
                      ) : (
                        label
                      )}
                    </div>
                  </>
                )}
                <span
                  className={
                    "shrink-0 text-sm " +
                    (state === "failed" ? "text-danger" : "text-secondary")
                  }
                >
                  {
                    {
                      pending: "关联中",
                      linked: "已关联",
                      failed: "关联失败",
                      restricted: "受保护 · 需管理员授权",
                    }[state]
                  }
                </span>
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="px-4 py-9 text-center text-secondary">
          还没有提交过账号或帖子
        </p>
      )}
    </>
  );
}

export function Restricted() {
  return (
    <div className="px-6 py-12 text-center">
      <h2 className="text-xl font-bold">仅管理员可访问此页</h2>
      <Link className={button + " mt-4"} href="/">返回首页</Link>
    </div>
  );
}
