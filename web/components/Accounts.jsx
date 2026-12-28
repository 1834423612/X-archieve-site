"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { mutate, useResource } from "./client";
import { useSession } from "./SessionGate";
import { Composer } from "./Navigation";
import { ErrorBox, Loading } from "./Shared";
import Icon from "./Icon";
import { button, iconButton, textButton } from "./styles";

const permissions = [
  ["canCaptureAccount", "抓取账号"],
  ["canCapturePost", "抓取帖子"],
  ["canDeletePost", "删除帖子"],
  ["canDeleteMedia", "删除媒体"],
  ["canViewProtected", "查看受保护归档"],
];

function Person({ initial, hidden }) {
  const [user, setUser] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function save(name, value) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const result = await mutate("/auth/users/" + user.id, "PATCH", { [name]: value });
      setUser(result.user);
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <li hidden={hidden} className="border-b border-line px-4 py-4">
      <div className="flex items-center gap-3">
        <span className="grid size-10 shrink-0 place-items-center rounded-full bg-surface text-lg font-bold uppercase">
          {user.username[0]}
        </span>
        <b className="min-w-0 flex-1 break-all">{user.username}</b>
        <span className="shrink-0 text-sm text-secondary">
          {user.role === "admin" ? "管理员" : busy ? "保存中…" : "普通用户"}
        </span>
      </div>
      {user.role === "user" && (
        <div role="group" aria-label={user.username} className="mt-2 grid grid-cols-2 gap-x-5 text-sm min-[450px]:pl-[52px]">
          {permissions.map(([name, label]) => (
            <button key={name} type="button" role="switch" aria-checked={!!user[name]}
              disabled={busy} onClick={() => save(name, !user[name])}
              className="group flex min-h-11 items-center justify-between gap-1 rounded-lg px-1 last:col-span-2 hover:bg-hover disabled:opacity-60">
              {label}
              <span className="flex h-[22px] w-9 shrink-0 items-center rounded-full bg-secondary p-[3px] group-aria-checked:bg-accent">
                <span className="size-4 rounded-full bg-white shadow-sm group-aria-checked:translate-x-[14px] motion-safe:transition-transform" />
              </span>
            </button>
          ))}
        </div>
      )}
      {error && <ErrorBox text={error} />}
    </li>
  );
}

export function Users() {
  const [revision, reload] = useState(0);
  const { data, error } = useResource("/auth/users", revision);
  const [filter, setFilter] = useState("");
  if (error) return <ErrorBox text={error} retry={() => reload(revision + 1)} />;
  if (!data) return <Loading />;
  const matches = (u) => u.username.toLowerCase().includes(filter.trim().toLowerCase());
  return (
    <>
      <section className="border-b border-line p-4">
        <input type="search" aria-label="查找用户" placeholder="查找用户名" value={filter}
          className="min-h-11 w-full rounded-full bg-surface px-4 text-base" onChange={(e) => setFilter(e.target.value)} />
        <p className="mt-3 text-sm leading-5 text-secondary">
          每项权限单独保存。删除只影响用户自己的归档。查看受保护归档仅限已关联的账号和帖子。
        </p>
      </section>
      <ul>
        {data.users.map((user) => <Person key={user.id} initial={user} hidden={!matches(user)} />)}
      </ul>
      {!data.users.some(matches) && <p className="px-4 py-8 text-center text-secondary">没有匹配的用户</p>}
    </>
  );
}

export function MyCaptures({ revision, done }) {
  const { capture } = useSession();
  const [version, reload] = useState(0);
  const { data, error } = useResource("/mine", revision + version, true);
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
      {capture ? <Composer embedded done={done} /> : (
        <p className="border-b border-line px-4 py-4 text-sm text-secondary">
          当前账号未开通抓取权限。你仍可
          <Link href="/account-import" className={textButton}>绑定 X 账号并导入自己的数据</Link>。
        </p>
      )}
      <div className="flex items-center justify-between border-b border-line px-4 py-2">
        <h2 className="text-lg font-bold">我的归档请求</h2>
        <button className={iconButton} aria-label="刷新我的抓取" onClick={refresh}>
          <Icon icon="lucide:refresh-cw" size={17} />
        </button>
      </div>
      {error ? <ErrorBox text={error} retry={refresh} /> : !data ? <Loading /> : data.items.length ? (
        <ul className="divide-y divide-line border-b border-line">
          {data.items.map(({ kind, target, state, uid }) => {
            const account = kind === "handle";
            const label = account ? "@" + target : "帖子 " + target;
            const href = account ? uid && "/authors/" + encodeURIComponent(uid) : "/posts/" + encodeURIComponent(target);
            return (
              <li key={kind + ":" + target} className="flex items-center gap-3 px-4 py-3">
                <span className="grid size-10 shrink-0 place-items-center rounded-full bg-surface text-secondary">
                  <Icon icon={account ? "lucide:user-round" : "lucide:file-text"} />
                </span>
                <div className="min-w-0 flex-1 break-all font-semibold">
                  {state === "linked" && href ? <Link className="hover:underline" href={href}>{label}</Link> : label}
                </div>
                <span className={"shrink-0 text-sm " + (state === "failed" ? "text-danger" : "text-secondary")}>
                  {{ pending: "关联中", linked: "已关联", failed: "关联失败", restricted: "受保护 · 需管理员授权" }[state]}
                </span>
              </li>
            );
          })}
        </ul>
      ) : <p className="px-4 py-9 text-center text-secondary">还没有提交过账号或帖子</p>}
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
