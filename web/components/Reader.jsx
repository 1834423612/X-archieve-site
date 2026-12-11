"use client";

// Archive shell adapted from TweetNook v1.6.0 index.html and fragments/header.html.
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useRef, useState } from "react";
import Icon from "./Icon";
import { Avatar, Empty, ErrorBox, Loading } from "./Shared";
import { Feed, PostDetail } from "./Timeline";
import { Manage } from "./Manage";
import AuthorExport from "./AuthorExport";
import { dateLabel, localMedia, queryPath, useResource } from "./client";
import { cameFromFeed } from "./reading-position";
import { button, dialogStyle, iconButton, muted } from "./styles";

const tabs = [
  ["", "全部帖子"],
  ["likes", "喜欢"],
  ["bookmarks", "书签"],
  ["media", "媒体"],
];
const titles = { authors: "归档作者", manage: "归档管理", posts: "帖子详情" };

function ArchiveTabs({ section, filters }) {
  const active = section === "search" ? "" : section;
  return (
    <nav
      className="grid h-[54px] grid-cols-4 border-b border-line"
      aria-label="归档集合"
    >
      {tabs.map(([path, label], i) => (
        <Link
          key={path}
          prefetch={false}
          href={queryPath("/" + path, {
            ...filters,
            ...(path === "" ? { collection: "all" } : {}),
          })}
          onClick={() => {
            document.cookie =
              "archive_collection=" +
              (path || "all") +
              "; Path=/; Max-Age=31536000; SameSite=Strict";
          }}
          onKeyDown={(e) => {
            if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key))
              return;
            e.preventDefault();
            const n =
              e.key === "Home"
                ? 0
                : e.key === "End"
                  ? tabs.length - 1
                  : (i + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) %
                    tabs.length;
            e.currentTarget.parentElement.children[n].focus();
          }}
          aria-current={active === path ? "page" : undefined}
          className="group flex items-center justify-center font-medium text-secondary hover:bg-surface aria-[current=page]:font-bold aria-[current=page]:text-content"
        >
          <span className="relative flex h-full items-center group-aria-[current=page]:after:absolute group-aria-[current=page]:after:inset-x-0 group-aria-[current=page]:after:bottom-0 group-aria-[current=page]:after:h-1 group-aria-[current=page]:after:min-w-8 group-aria-[current=page]:after:rounded-full group-aria-[current=page]:after:bg-accent">
            {label}
          </span>
        </Link>
      ))}
    </nav>
  );
}

function ArchiveDialog({ name, close, children }) {
  const ref = useRef(null);
  return (
    <dialog
      ref={(el) => {
        ref.current = el;
        if (el && !el.open) el.showModal();
      }}
      aria-label={name}
      onCancel={close}
      onClose={close}
      onClick={(e) => {
        if (e.target === ref.current) {
          const box = ref.current.getBoundingClientRect();
          if (
            e.clientX < box.left ||
            e.clientX > box.right ||
            e.clientY < box.top ||
            e.clientY > box.bottom
          )
            ref.current.close();
        }
      }}
      className={dialogStyle}
    >
      <div className="mb-4 flex items-center gap-2">
        <button
          className={iconButton}
          aria-label={"关闭" + name}
          onClick={() => ref.current.close()}
        >
          <Icon icon="lucide:x" />
        </button>
        <h2 className="text-xl font-extrabold">{name}</h2>
      </div>
      {children}
    </dialog>
  );
}

function Settings({ close }) {
  const [theme, setTheme] = useState(
    () => document.documentElement.dataset.theme || "light",
  );
  function change(value) {
    setTheme(value);
    document.documentElement.dataset.theme = value;
    document.cookie =
      "archive_theme=" + value + "; Path=/; Max-Age=31536000; SameSite=Strict";
  }
  return (
    <ArchiveDialog name="设置" close={close}>
      <fieldset>
        <legend className="font-bold">外观</legend>
        <div className="my-3 flex gap-2">
          {[
            ["light", "经典浅色", "lucide:sun"],
            ["dark", "经典深色", "lucide:moon"],
          ].map(([v, label, icon]) => (
            <button
              key={v}
              onClick={() => change(v)}
              aria-pressed={theme === v}
              className={
                button + " aria-pressed:border-accent aria-pressed:bg-accent/10"
              }
            >
              <Icon icon={icon} size={16} />
              {label}
            </button>
          ))}
        </div>
      </fieldset>
      <nav
        aria-label="归档工具"
        className="mt-4 divide-y divide-line border-y border-line"
      >
        {[
          ["/authors", "归档作者", "lucide:users"],
          ["/manage", "管理归档", "lucide:database"],
          ["/", "返回首页", "lucide:archive"],
        ].map(([url, label, icon]) => (
          <Link
            key={url}
            className="flex min-h-12 items-center gap-3 px-2 hover:bg-surface"
            onClick={close}
            href={url}
          >
            <Icon icon={icon} size={18} />
            {label}
            <Icon className="ml-auto" icon="lucide:chevron-right" size={15} />
          </Link>
        ))}
      </nav>
      <p className="mt-5 text-[13px] text-secondary">
        归档界面改编自 TweetNook v1.6.0。{" "}
        <a
          className="text-link hover:underline"
          href="/licenses/TweetNook-2.0.txt"
        >
          Apache 2.0 许可证
        </a>
      </p>
    </ArchiveDialog>
  );
}

function Summary({ status, retry, close }) {
  return (
    <ArchiveDialog name="归档统计" close={close}>
      {status.error ? (
        <ErrorBox text={status.error} retry={retry} />
      ) : !status.data ? (
        <Loading />
      ) : (
        <dl className="divide-y divide-line">
          {[
            ["归档帖子", status.data.posts],
            ["归档作者", status.data.accounts],
            [
              "已校验媒体",
              status.data.verifiedMedia + " / " + status.data.discoveredMedia,
            ],
          ].map(([label, value]) => (
            <div key={label} className="flex justify-between gap-3 py-3">
              <dt className="text-secondary">{label}</dt>
              <dd className="font-bold tabular-nums">{value}</dd>
            </div>
          ))}
        </dl>
      )}
    </ArchiveDialog>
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
    <ul className="divide-y divide-line">
      {accounts.data.accounts.map((a) => (
        <li key={a.id}>
          <Link
            href={"/authors/" + encodeURIComponent(a.id)}
            className="flex gap-3 px-4 py-3 hover:bg-surface"
          >
            <Avatar author={a} />
            <span className="min-w-0">
              <b>{a.name}</b>
              {a.handle && (
                <span className="ml-1 text-secondary">@{a.handle}</span>
              )}
              {a.bio && (
                <span className="mt-1 block whitespace-pre-wrap wrap-anywhere">
                  {a.bio}
                </span>
              )}
            </span>
          </Link>
        </li>
      ))}
    </ul>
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
      <section className="border-b border-line">
        {localMedia(a.banner) && (
          <img
            src={localMedia(a.banner)}
            alt=""
            className="aspect-[3/1] w-full object-cover"
          />
        )}
        <div className="p-4">
          <Avatar author={a} large />
          <h2 className="mt-2 text-xl font-extrabold">{a.name}</h2>
          {a.handle && <p className={muted}>@{a.handle}</p>}
          {a.bio && (
            <p className="mt-3 whitespace-pre-wrap wrap-anywhere">{a.bio}</p>
          )}
          <AuthorExport key={a.id} accountId={a.id} />
        </div>
      </section>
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
  const router = useRouter();
  const [revision, setRevision] = useState(0),
    [dialog, setDialog] = useState(null);
  const refresh = useCallback(() => setRevision((n) => n + 1), []);
  const status = useResource("/status", revision),
    accounts = useResource(
      section === "authors" && !id ? "/accounts" : null,
      revision,
    );
  const list = !Object.hasOwn(titles, section);
  const last = status.data?.targets
    .map((t) => t.lastSuccess)
    .filter(Boolean)
    .sort()
    .at(-1);
  const jobs = status.data?.jobs.filter((j) =>
    ["ready", "leased"].includes(j.state),
  ).length;
  const sub = last
    ? "上次同步 " + dateLabel(last)
    : jobs
      ? jobs + " 个归档任务待处理"
      : "本地归档";
  const util = iconButton + " size-11 text-content";
  return (
    <div className="mx-auto min-h-dvh w-full max-w-[600px] border-line min-[641px]:border-x bg-canvas">
      <a
        className="fixed -top-16 z-50 rounded bg-content px-3 py-2 text-canvas focus:top-2"
        href="#reading"
      >
        跳到正文
      </a>
      <header className="sticky top-0 z-30 bg-canvas/95 backdrop-blur-md">
        <div className="flex min-h-14 items-center gap-2 py-1.5 pr-2 pl-4">
          {!list && (
            <Link
              className={util + " -ml-2"}
              aria-label="返回时间线"
              href="/"
              onClick={(e) => {
                if (section === "posts" && cameFromFeed(id)) {
                  e.preventDefault();
                  router.back();
                }
              }}
            >
              <Icon icon="lucide:arrow-left" size={20} />
            </Link>
          )}
          <div className="min-w-0 flex-1">
            <h1 className="truncate text-xl leading-6 font-extrabold">
              {list
                ? "我的归档"
                : section === "authors" && id
                  ? "作者主页"
                  : titles[section]}
            </h1>
            {list && (
              <p className="mt-px truncate text-[13px] leading-4 text-secondary">
                {sub}
              </p>
            )}
          </div>
          <div className="flex shrink-0">
            <Link
              href="/manage"
              className={util}
              title="归档任务"
              aria-label="归档任务"
            >
              <Icon icon="lucide:database-backup" size={20} />
            </Link>
            <button
              className={util}
              title="归档统计"
              aria-label="归档统计"
              onClick={() => setDialog("stats")}
            >
              <Icon icon="lucide:chart-no-axes-column" size={20} />
            </button>
            <button
              className={util}
              title="设置"
              aria-label="设置"
              onClick={() => setDialog("settings")}
            >
              <Icon icon="lucide:settings" size={20} />
            </button>
          </div>
        </div>
        {list ? (
          <ArchiveTabs section={section} filters={filters} />
        ) : (
          <div className="border-b border-line" />
        )}
      </header>
      <main id="reading" className="min-w-0 focus:outline-none" tabIndex={-1}>
        {section === "manage" ? (
          <div className="px-4 pb-8">
            <Manage status={status} refresh={refresh} />
          </div>
        ) : section === "authors" ? (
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
        ) : section === "posts" ? (
          <PostDetail id={id} revision={revision} retry={refresh} />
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
      {dialog === "settings" && <Settings close={() => setDialog(null)} />}
      {dialog === "stats" && (
        <Summary
          status={status}
          retry={refresh}
          close={() => setDialog(null)}
        />
      )}
    </div>
  );
}
