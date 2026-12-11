"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import Icon from "./Icon";
import {
  button,
  iconButton,
  muted,
  panel,
  rowLink,
  smallHeading,
} from "./styles";
import { Feed, PostDetail } from "./Timeline";
import { Manage } from "./Manage";
import { Avatar, Empty, ErrorBox, Loading } from "./Shared";
import { localMedia, queryPath, useResource } from "./client";

const groups = [
  [
    ["", "首页", "lucide:house"],
    ["authors", "归档作者", "lucide:users"],
    ["media", "媒体库", "lucide:images"],
  ],
  [
    ["bookmarks", "书签", "lucide:bookmark"],
    ["likes", "喜欢", "lucide:heart"],
  ],
  [["manage", "管理归档", "lucide:folder-input"]],
];
const sections = {
  "": "时间线",
  authors: "归档作者",
  media: "媒体库",
  bookmarks: "书签",
  likes: "喜欢",
  manage: "管理归档",
  search: "搜索结果",
  posts: "帖子详情",
};

function Brand() {
  return (
    <Link
      className="ml-2 flex w-fit items-center gap-3 text-[25px] leading-none font-extrabold tracking-wide text-[#302b47] [&_small]:mt-1.5 [&_small]:block [&_small]:text-[11px] [&_small]:font-medium [&_small]:tracking-[2px] [&_small]:text-dim"
      href="/"
      aria-label="叠存首页"
    >
      <span className="grid size-11 place-items-center rounded-xl bg-iris text-white shadow-[inset_0_1px_0_#897cc9]">
        <Icon icon="lucide:layers" size={25} />
      </span>
      <span>
        叠存<small>私人归档</small>
      </span>
    </Link>
  );
}

function Navigation({ section, close }) {
  return (
    <>
      <Brand />
      <nav className="mt-11 flex flex-col gap-6" aria-label="主导航">
        {groups.map((group, index) => (
          <div className="flex flex-col gap-0.5" key={index}>
            <div className="mb-1 px-3 text-xs font-semibold text-dim">
              {["浏览", "收藏夹", "工作区"][index]}
            </div>
            {group.map(([path, name, icon]) => (
              <Link
                key={path}
                href={"/" + path}
                onClick={close}
                aria-current={section === path ? "page" : undefined}
                className="flex items-center gap-3 rounded-lg px-3 py-2.5 font-medium text-[#504d5d] hover:bg-[#e5e3ee] aria-[current=page]:bg-[#dfdaf2] aria-[current=page]:font-semibold aria-[current=page]:text-iris-dark"
              >
                <Icon icon={icon} size={19} />
                <span>{name}</span>
              </Link>
            ))}
          </div>
        ))}
      </nav>
      <div className="mx-1.5 mt-auto flex items-center gap-2.5 border-t border-[#d8d6e2] px-1 pt-5 text-[13px] text-dim">
        <Icon icon="lucide:server" size={17} />
        <span>本地工作区</span>
      </div>
    </>
  );
}

function SearchForm({ initial = "" }) {
  const [query, set] = useState(initial);
  const router = useRouter();
  return (
    <form
      className="flex h-9 w-[47%] max-w-[310px] min-w-32 items-center gap-2 rounded-lg border border-stroke bg-page pr-1.5 pl-3 text-dim focus-within:outline-2 focus-within:outline-iris rail:w-1/3 [&_input]:w-full [&_input]:min-w-0 [&_input]:text-[13px] [&_input]:text-ink [&_input]:outline-none [&_button]:grid [&_button]:size-7 [&_button]:shrink-0 [&_button]:place-items-center [&_button]:rounded-md [&_button:hover]:bg-lilac"
      role="search"
      onSubmit={(event) => {
        event.preventDefault();
        router.push(queryPath("/search", { q: query.trim() }));
      }}
    >
      <Icon icon="lucide:search" size={18} />
      <input
        name="q"
        type="search"
        aria-label="搜索归档"
        placeholder="搜索归档内容"
        value={query}
        onChange={(event) => set(event.target.value)}
      />
      <button type="submit" aria-label="提交搜索" title="搜索">
        <Icon icon="lucide:arrow-up-right" size={17} />
      </button>
    </form>
  );
}

function Aside({ status, accounts, retry, manage }) {
  return (
    <aside
      className="sticky top-5 hidden min-w-0 gap-4 p-2 context:grid"
      aria-label="归档概览"
    >
      {manage && (
        <div className={panel + " min-w-0 overflow-hidden px-4 pt-4"}>
          <h2 className={smallHeading}>
            <Icon icon="lucide:database" size={17} />
            馆藏概览
          </h2>
          {status.error ? (
            <ErrorBox text={status.error} retry={retry} />
          ) : !status.data ? (
            <Loading />
          ) : (
            <>
              <dl className="my-4 grid grid-cols-2 gap-2 [&_dt]:text-xs [&_dt]:text-dim [&_dd]:text-[27px] [&_dd]:leading-snug [&_dd]:font-semibold [&_dd]:tabular-nums">
                <div>
                  <dt>归档帖子</dt>
                  <dd>{status.data.posts.toLocaleString()}</dd>
                </div>
                <div>
                  <dt>归档作者</dt>
                  <dd>{status.data.accounts.toLocaleString()}</dd>
                </div>
              </dl>
              <div className="text-xs text-dim [&>div]:mb-2 [&>div]:flex [&>div]:justify-between [&_progress]:block [&_progress]:h-1.5 [&_progress]:w-full [&_progress]:appearance-none [&_progress]:overflow-hidden [&_progress]:rounded-full [&_progress]:bg-lilac [&_progress::-webkit-progress-bar]:bg-lilac [&_progress::-webkit-progress-value]:bg-iris [&_progress::-moz-progress-bar]:bg-iris">
                <div>
                  <span>已校验媒体</span>
                  <strong>
                    {status.data.verifiedMedia} / {status.data.discoveredMedia}
                  </strong>
                </div>
                <progress
                  aria-label="已校验媒体"
                  value={status.data.verifiedMedia}
                  max={status.data.discoveredMedia || 1}
                />
              </div>
            </>
          )}
          <Link className={rowLink} href="/manage">
            查看归档任务
            <Icon icon="lucide:chevron-right" size={15} />
          </Link>
        </div>
      )}
      <div className="min-w-0 px-4 pt-4">
        <h2 className={smallHeading}>
          <Icon icon="lucide:users" size={17} />
          作者索引
        </h2>
        {accounts.error ? (
          <ErrorBox text={accounts.error} retry={retry} />
        ) : !accounts.data ? (
          <Loading />
        ) : !accounts.data.accounts.length ? (
          <p className={muted + " mt-4"}>导入帖子后，可在这里查看作者。</p>
        ) : (
          <ul className="mt-3 space-y-2.5 [&_a]:flex [&_a]:items-center [&_a]:gap-2.5 [&_a>span:last-child]:min-w-0 [&_b]:block [&_b]:truncate [&_b]:text-[13px] [&_small]:block [&_small]:truncate [&_small]:text-xs [&_small]:text-dim">
            {accounts.data.accounts.slice(0, 5).map((a) => (
              <li key={a.id}>
                <Link href={"/authors/" + encodeURIComponent(a.id)}>
                  <Avatar author={a} small />
                  <span>
                    <b>{a.name}</b>
                    {a.handle && <small>@{a.handle}</small>}
                  </span>
                </Link>
              </li>
            ))}
          </ul>
        )}
        <Link className={rowLink} href="/authors">
          全部作者
          <Icon icon="lucide:chevron-right" size={15} />
        </Link>
      </div>
    </aside>
  );
}

function Authors({ accounts, retry }) {
  if (accounts.error) return <ErrorBox text={accounts.error} retry={retry} />;
  if (!accounts.data) return <Loading />;
  if (!accounts.data.accounts.length)
    return (
      <Empty
        title="还没有归档作者"
        info="导入帖子后，作者会出现在这里。"
        manage
      />
    );
  return (
    <div className={panel + " divide-y divide-stroke overflow-hidden"}>
      {accounts.data.accounts.map((author) => (
        <Link
          className="flex items-center gap-3 p-4 hover:bg-page [&>div]:min-w-0 [&>div]:flex-1 [&>div]:wrap-anywhere [&_small]:block [&_small]:text-dim [&_p]:mt-1 [&_p]:text-[13px]"
          href={"/authors/" + encodeURIComponent(author.id)}
          key={author.id}
        >
          <Avatar author={author} />
          <div>
            <strong>{author.name}</strong>
            {author.handle && <small>@{author.handle}</small>}
            {author.bio && <p>{author.bio}</p>}
          </div>
          <Icon icon="lucide:chevron-right" size={18} />
        </Link>
      ))}
    </div>
  );
}

function Profile({ id, filters, revision, retry }) {
  const { data, error } = useResource(
    "/accounts/" + encodeURIComponent(id),
    revision,
  );
  if (error) return <ErrorBox text={error} retry={retry} />;
  if (!data) return <Loading />;
  const a = data.account;
  return (
    <>
      <header
        className={
          panel +
          " mb-4 flex flex-wrap items-center gap-3 p-5 [&_h1]:text-2xl [&_h1]:font-bold [&_p]:w-full [&_p]:whitespace-pre-wrap [&_p]:wrap-anywhere [&_p]:text-sm [&_p]:text-dim [&>div>span]:text-sm [&>div>span]:text-dim"
        }
      >
        {localMedia(a.banner) && (
          <img
            className="h-36 w-full rounded-lg object-cover"
            src={localMedia(a.banner)}
            alt=""
          />
        )}
        <Avatar author={a} />
        <div>
          <h1>{a.name}</h1>
          {a.handle && <span>@{a.handle}</span>}
        </div>
        {a.bio && <p>{a.bio}</p>}
      </header>
      <Feed
        section="authors"
        id={id}
        filters={filters}
        revision={revision}
        retry={retry}
      />
    </>
  );
}

export default function Reader({ section, id, filters }) {
  const [revision, setRevision] = useState(0);
  const refresh = useCallback(() => setRevision((n) => n + 1), []);
  const status = useResource(section === "manage" ? "/status" : null, revision);
  const accounts = useResource("/accounts", revision);
  const menu = useRef(null);
  const close = () => menu.current?.close();
  useEffect(close, [section, id]);
  return (
    <div className="mx-auto grid min-h-dvh max-w-[1220px] grid-cols-1 bg-white rail:grid-cols-[174px_minmax(0,1fr)] xl:grid-cols-[205px_minmax(0,1fr)]">
      <a
        className="fixed -top-20 left-4 z-50 rounded bg-white px-4 py-2 focus:top-3"
        href="#reading"
      >
        跳到正文
      </a>
      <aside className="sticky top-0 hidden h-dvh flex-col border-r border-stroke bg-white px-3 pt-6 pb-5 rail:flex xl:px-[18px]">
        <Navigation section={section} />
      </aside>
      <dialog
        ref={menu}
        className="m-0 h-dvh max-h-none w-[min(290px,85vw)] border-none bg-white text-ink [&>div]:flex [&>div]:h-full [&>div]:flex-col [&>div]:overflow-auto [&>div]:px-4 [&>div]:py-6"
        aria-label="导航菜单"
        onClick={(event) => {
          if (event.target === menu.current) close();
        }}
      >
        <div>
          <button
            className={iconButton + " absolute top-2.5 right-2.5"}
            type="button"
            onClick={close}
            aria-label="关闭菜单"
          >
            <Icon icon="lucide:x" />
          </button>
          <Navigation section={section} close={close} />
        </div>
      </dialog>
      <div className="flex min-h-dvh min-w-0 flex-col">
        <header className="flex min-h-14 items-center justify-between gap-3 border-b border-stroke bg-white px-3.5 py-2 rail:px-5">
          <div className="flex items-center gap-1 text-[13px] whitespace-nowrap text-dim rail:gap-2 [&>a]:hidden [&>a]:hover:underline rail:[&>a]:block [&>svg]:hidden rail:[&>svg]:block [&>span]:font-semibold [&>span]:text-ink">
            <button
              className={iconButton + " rail:hidden"}
              aria-label="打开菜单"
              onClick={() => menu.current.showModal()}
            >
              <Icon icon="lucide:menu" size={21} />
            </button>
            {section === "posts" || (section === "authors" && id) ? (
              <span>{sections[section]}</span>
            ) : (
              <h1 className="text-lg font-bold text-ink">
                {sections[section]}
              </h1>
            )}
          </div>
          <SearchForm initial={filters.q} key={filters.q || ""} />
        </header>
        <div className="mx-auto grid flex-1 w-full grid-cols-1 items-start pb-9 context:grid-cols-[minmax(0,1fr)_230px] xl:grid-cols-[minmax(0,1fr)_255px]">
          <main
            className={
              "min-w-0 min-h-full focus:outline-none focus-visible:outline-2 context:border-r context:border-stroke " +
              (["manage", "posts", "authors"].includes(section)
                ? "p-4 rail:p-5"
                : "")
            }
            id="reading"
            tabIndex={-1}
          >
            {(section === "manage" || (section === "search" && filters.q)) && (
              <header className="mb-4 flex items-center justify-between gap-3 rail:mb-5 [&_h1]:text-[clamp(28px,2.45vw,38px)] [&_h1]:leading-tight [&_h1]:font-bold [&_h1]:tracking-tight [&_p]:mt-2 [&_p]:text-xs [&_p]:text-dim rail:[&_p]:text-sm">
                <div>
                  {section === "manage" && (
                    <p>添加归档来源，查看任务和媒体保存进度。</p>
                  )}
                  {section === "search" && filters.q && (
                    <p>检索词「{filters.q}」</p>
                  )}
                </div>
              </header>
            )}
            {section === "authors" ? (
              id ? (
                <Profile
                  id={id}
                  filters={filters}
                  revision={revision}
                  retry={refresh}
                />
              ) : (
                <Authors accounts={accounts} retry={refresh} />
              )
            ) : section === "manage" ? (
              <Manage status={status} refresh={refresh} />
            ) : section === "posts" ? (
              <PostDetail
                key={id}
                id={id}
                revision={revision}
                retry={refresh}
              />
            ) : (
              <Feed
                key={section}
                section={section}
                filters={filters}
                revision={revision}
                retry={refresh}
              />
            )}
          </main>
          <Aside
            manage={section === "manage"}
            status={status}
            accounts={accounts}
            retry={refresh}
          />
        </div>
        <nav
          aria-label="底部导航"
          className="fixed inset-x-0 bottom-0 z-20 flex justify-around border-t border-stroke bg-white pb-[env(safe-area-inset-bottom)] rail:hidden"
        >
          {[
            ["", "首页", "lucide:house"],
            ["search", "搜索", "lucide:search"],
            ["bookmarks", "书签", "lucide:bookmark"],
            ["media", "媒体库", "lucide:images"],
          ].map(([path, name, icon]) => (
            <Link
              key={path}
              href={"/" + path}
              aria-current={section === path ? "page" : undefined}
              className="flex min-h-12 flex-1 flex-col items-center justify-center gap-0.5 text-[10px] text-dim aria-[current=page]:font-semibold aria-[current=page]:text-iris-dark"
            >
              <Icon icon={icon} size={19} />
              {name}
            </Link>
          ))}
        </nav>
        <footer className="mt-auto mb-12 flex rail:mb-0 items-center justify-center gap-2 border-t border-stroke p-4 text-xs text-dim">
          <Icon icon="lucide:book-open" size={14} />
          叠存私人归档
        </footer>
      </div>
    </div>
  );
}
