"use client";

import ProfileFacts, { ProfileAbout, publicProfile } from "./ProfileFacts";
import ProfileBio from "./ProfileBio";
import { PostPopover, menuItem } from "./PostMenus";
import { CaptureSettings } from "./CapturePlan";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { memo, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useProfileDock } from "./MobileProfileBar";
import { useProfileMotion } from "./useProfileMotion";
import {
  AuthorIdentity,
  organizationAvatar,
  AuthorName,
  Avatar,
  ErrorBox,
  Loading,
  Empty,
} from "./Shared";
import { queryPath, mutate, localMedia, dateLabel } from "./client";
import Icon from "./Icon";
import { primary, button, iconButton } from "./styles";
import AuthorExport from "./AuthorExport";
import AuthorIndex from "./AuthorIndex";
import { authorOrder } from "./author-order.mjs";
import ReadingUpdates from "./ReadingUpdates";
import { useAuthorAliases, useSession } from "./SessionGate";
import { AnnotationActions, AnnotationPanel } from "./AuthorAnnotations";
import AuthorCleanupButton from "./AuthorCleanupButton";
import { FeedView, useFeedResource } from "./Timeline";
import { useReadingResource } from "./useReadingResource";
import { useViewState, usePanelTabs } from "./useViewMemory";
import { switchProfileTab, switchTab } from "./reading-position";

const authorPath = (a) =>
  a.id ? "/authors/" + encodeURIComponent(a.id) : "/crawl";
export function SearchBox({ filters, accounts, scoped = false }) {
  const aliases = useAuthorAliases();
  const router = useRouter();
  const [value, setValue] = useState(filters.q || "");
  const [open, setOpen] = useState(false);
  const input = useRef(null);
  const query = value.trim();
  const suggestions = useReadingResource(
    open && query && query !== "@" && !accounts.data ? "/accounts?limit=5" : null,
    0,
  );
  const matches =
    query && query !== "@"
      ? (accounts.data?.accounts ?? suggestions.data?.accounts ?? [])
          .filter((a) => matchesAuthor(a, query, aliases))
          .slice(0, 3)
      : [];
  const destination = queryPath("/search", {
    ...(scoped ? filters : {}),
    q: query,
  });
  return (
    <form
      role="search"
      onSubmit={(e) => {
        e.preventDefault();
        setOpen(false);
        input.current.blur();
        if (scoped) switchTab(router, destination);
        else router.push(destination);
      }}
      onKeyDown={(e) => {
        if (e.nativeEvent.isComposing) return;
        if (e.key === "Escape" && open) {
          e.preventDefault();
          input.current.focus();
          setOpen(false);
        } else if (open && ["ArrowDown", "ArrowUp"].includes(e.key)) {
          const options = Array.from(
            e.currentTarget.querySelectorAll("a[href]"),
          );
          if (!options.length) return;
          e.preventDefault();
          const current = options.indexOf(e.target);
          const next =
            e.key === "ArrowDown"
              ? current + 1
              : current === -1
                ? options.length - 1
                : current - 1;
          (options[next] ?? input.current).focus();
        }
      }}
      onBlur={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget)) setOpen(false);
      }}
      className="relative z-10 flex h-11 min-w-0 flex-1 items-center rounded-full border border-outline bg-canvas text-sm focus-within:border-accent focus-within:ring-1 focus-within:ring-accent"
    >
      <button
        type="submit"
        aria-label="提交搜索"
        className="grid h-10 w-9 shrink-0 place-items-center pl-1 text-secondary"
      >
        <Icon icon="lucide:search" size={16} />
      </button>
      <input
        type="search"
        ref={input}
        value={value}
        autoComplete="off"
        onFocus={() => setOpen(true)}
        onClick={() => setOpen(true)}
        onChange={(e) => {
          setValue(e.target.value);
          setOpen(true);
        }}
        placeholder={
          scoped && filters.author
            ? "搜索 @" + filters.author.replace(/^@/, "") + " 的帖子"
            : "搜索"
        }
        aria-label="搜索备份站"
        className="h-full min-w-0 flex-1 rounded-r-full pr-1 outline-none placeholder:text-secondary focus-visible:outline-none [&::-webkit-search-cancel-button]:hidden"
      />
      {value && (
        <button
          type="button"
          className="grid size-10 shrink-0 place-items-center rounded-full text-link hover:bg-accent/10"
          aria-label="清空搜索"
          onClick={() => {
            setValue("");
            input.current.focus();
            setOpen(true);
          }}
        >
          <Icon icon="lucide:circle-x" size={19} />
        </button>
      )}
      {open && (
        <div className="absolute inset-x-0 top-[calc(100%+4px)] max-h-[calc(100dvh-124px)] overflow-y-auto overscroll-contain rounded-xl border border-line bg-canvas text-[15px] shadow-[0_2px_14px_#53647140]">
          {query ? (
            <Link
              href={destination}
              onNavigate={(event) => {
                if (!scoped) return;
                event.preventDefault();
                switchTab(router, destination);
              }}
              prefetch={false}
              onClick={() => setOpen(false)}
              className="block truncate p-4 hover:bg-surface focus-visible:bg-surface focus-visible:-outline-offset-2"
            >
              搜索「{query}」
            </Link>
          ) : (
            <div className="p-4 text-secondary">输入关键词搜索已备份的帖子</div>
          )}
          {matches.length > 0 && (
            <p className="px-4 pt-2 text-sm font-bold">已归档的作者</p>
          )}
          {matches.map((a) => (
            <Link
              key={a.id || a.handle}
              prefetch={false}
              className="flex items-center gap-3 p-3 hover:bg-surface focus-visible:bg-surface focus-visible:-outline-offset-2"
              onClick={() => setOpen(false)}
              href={authorPath(a)}
            >
              <AuthorIdentity as="span" author={a} stacked />
            </Link>
          ))}
        </div>
      )}
    </form>
  );
}

export function Tabs({ label, tabs, active, profile = false }) {
  const router = useRouter();
  const nav = useProfileMotion(profile ? active : null);
  return (
    <nav ref={nav} aria-label={label} className="flex h-[53px] min-w-0 flex-1">
      {tabs.map(([id, name, url], i) => (
        <Link
          key={id}
          prefetch={false}
          href={url}
          onNavigate={(event) => {
            event.preventDefault();
            if (active === id) return;
            if (profile)
              return switchProfileTab(
                router,
                url,
                i === 0,
                active === tabs[0][0],
              );
            switchTab(router, url, i === 0);
          }}
          aria-current={active === id ? "page" : undefined}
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
            e.currentTarget.parentElement.children[n].focus({
              preventScroll: true,
            });
          }}
          className="group flex min-w-0 flex-1 items-center justify-center font-medium text-secondary transition-colors duration-200 hover:bg-content/10 aria-[current=page]:font-bold aria-[current=page]:text-content"
        >
          <span
            className={
              "relative flex h-full items-center justify-center whitespace-nowrap " +
              (profile ? "max-[679px]:w-full" : "w-full")
            }
          >
            {name}
            {active === id && (
              <span
                className={
                  "tab-line absolute inset-x-0 bottom-0 rounded-full " +
                  (profile
                    ? "h-[3px] bg-content min-[680px]:h-1 min-[680px]:bg-accent"
                    : "h-[3px] min-w-8 bg-content")
                }
              />
            )}
          </span>
        </Link>
      ))}
    </nav>
  );
}

function matchesAuthor(a, q, aliases) {
  const query = q.trim().normalize("NFKC").toLowerCase();
  if (!query) return true;
  const handle = (a.handle || "").replace(/^@/, "").toLowerCase();
  if (query.startsWith("@")) return !!handle && handle.includes(query.slice(1));
  return (
    handle.includes(query) ||
    (aliases[a.id] || "").normalize("NFKC").toLowerCase().includes(query) ||
    (a.name || "").normalize("NFKC").toLowerCase().includes(query)
  );
}

function SyncControl({ author: a, status, refresh, notify, dock }) {
  const [pending, setPending] = useState(false);
  const targets = status.data?.targets;
  if (!a.handle || !Array.isArray(targets) || hasSourceIssue(a)) return null;
  const target = targets.find((t) =>
    t.author?.id && a.id
      ? t.author.id === a.id
      : t.handle.toLowerCase() === a.handle.toLowerCase(),
  );
  const active = ["ready", "waiting", "syncing"].includes(target?.state);
  if (target && !active && target.state !== "disabled")
    return (
      <Link className={button} href="/crawl" prefetch={false}>
        管理同步
      </Link>
    );
  if (!target) {
    const add = <CaptureSettings join author={a} refresh={refresh} notify={notify} />;
    return dock ? createPortal(add, dock) : add;
  }
  const once = target.capturePolicy?.scheduled === false;
  const again = once && target.state === "waiting";
  const label = again ? "立即同步" : active ? "暂停同步" : "恢复同步";
  async function toggle() {
    if (pending) return;
    setPending(true);
    try {
      await mutate(
        "/targets/" +
          encodeURIComponent(target.handle) +
          (again ? "/sync" : active ? "/pause" : "/resume"),
        "POST",
        {},
      );
      notify(
        again
          ? "已安排 @" + a.handle + " 再同步一次"
          : active
            ? "已暂停 @" + a.handle + " 的同步，保留历史归档"
            : "已恢复 @" + a.handle + (once ? " 的本次同步" : " 的定期同步"),
      );
      refresh();
    } catch (e) {
      notify(e.message);
    } finally {
      setPending(false);
    }
  }
  const control = (
    <button
      type="button"
      className={
        (active ? button : primary) + " shrink-0 whitespace-nowrap text-sm"
      }
      disabled={pending}
      onClick={toggle}
      title={
        again ? "再同步一次，保留当前频率" : active ? "暂停抓取，保留历史归档" : "恢复此账号的同步"
      }
      aria-label={label + " @" + a.handle}
    >
      {pending ? "处理中" : label}
    </button>
  );
  return dock ? createPortal(control, dock) : control;
}

const statuses = {
  all: "全部作者",
  protected: "私密账号",
  suspended: "原站已停用",
  suspected: "疑似停用",
  public: "公开账号",
  unknown: "暂无资料",
};
const orders = { az: "昵称 A–Z", za: "昵称 Z–A", posts: "帖子最多" };
const isOrder = (value) => Object.hasOwn(orders, value);

function accountStatus(a) {
  if (a.accountStatus !== "all" && Object.hasOwn(statuses, a.accountStatus))
    return a.accountStatus;
  if (a.remoteState === "suspended" && a.id) return "suspended";
  if (a.protected || a.remoteState === "protected") return "protected";
  return "unknown";
}

function hasSourceIssue(a) {
  return accountStatus(a) === "suspended";
}

function AuthorSource({ a, viewing = false, directory = false }) {
  const status = accountStatus(a);
  if (
    !directory &&
    !viewing &&
    !hasSourceIssue(a) &&
    !a.unavailablePosts &&
    status !== "suspected"
  )
    return null;
  const path = authorPath(a);
  return (
    <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-[13px] leading-5">
      {hasSourceIssue(a) ? (
        <span
          title="本站已保留现有归档。"
          className="inline-flex items-center gap-1 rounded-full bg-surface px-2.5 py-1 text-secondary"
        >
          <Icon icon="lucide:user-round-minus" size={14} />
          来源报告账号已停用
        </span>
      ) : directory || status === "suspected" ? (
        <span className="inline-flex items-center gap-1 text-secondary">
          {status === "suspected" && (
            <Icon icon="lucide:circle-help" size={14} />
          )}
          {statuses[status]}
        </span>
      ) : null}
      {directory && typeof a.count === "number" && (
        <span className="text-secondary tabular-nums">
          · {a.count.toLocaleString("zh-CN")} 帖子
        </span>
      )}
      {a.id && (viewing || a.unavailablePosts > 0) && (
        <Link
          className="relative inline-flex min-h-7 items-center gap-0.5 text-secondary hover:text-link hover:underline"
          href={
            viewing
              ? path
              : queryPath(path, { kind: "all", remote: "unavailable" })
          }
          prefetch={false}
        >
          {viewing
            ? "返回作者时间线"
            : a.unavailablePosts.toLocaleString("zh-CN") + " 条帖子在 X 不可见"}
          <Icon icon="lucide:chevron-right" size={15} />
        </Link>
      )}
    </div>
  );
}

const AuthorRow = memo(function AuthorRow({ a }) {
  return (
    <li
      data-reading-item={"author-" + (a.id || a.handle)}
      className="relative px-4 py-3 transition-colors duration-200 hover:bg-hover"
    >
      <AuthorIdentity
        author={a}
        href={authorPath(a)}
        linkClassName="after:absolute after:inset-0"
        trailing={<AuthorCleanupButton author={a} />}
        stacked
      >
        <AuthorSource a={a} directory />
        {a.bio && (
          <p dir="auto" className="mt-1 whitespace-pre-wrap wrap-anywhere">
            <ProfileBio author={a} />
          </p>
        )}
      </AuthorIdentity>
    </li>
  );
});

function directoryGroups(accounts, value, status, order, aliases) {
  const counts = { all: accounts.length };
  const matches = [];
  for (const author of accounts) {
    const state = accountStatus(author);
    counts[state] = (counts[state] || 0) + 1;
    if ((status !== "all" && state !== status) || !matchesAuthor(author, value, aliases))
      continue;
    matches.push(author);
  }
  return { counts, ...authorOrder(matches, order, aliases) };
}

function Directory({ all, remote, resource }) {
  const aliases = useAuthorAliases();
  const [value, setValue] = useViewState("author-query", "");
  const [order, changeOrder] = useViewState("author-order", "az", isOrder);
  const status = remote === "unavailable" ? "suspended" : remote || "all";
  const search = useRef(null);
  const headings = useRef([]);
  const tabs = useRef(null);
  const jump = useRef(null);
  const additions = useMemo(() => {
    if (!resource.notice || !resource.pending) return [];
    const known = new Set(all.map((a) => a.id || a.handle));
    return resource.pending.accounts.filter(
      (a) =>
        !known.has(a.id || a.handle) &&
        (status === "all" || accountStatus(a) === status),
    );
  }, [resource.notice, resource.pending, all, status]);
  const { counts, letters, groups } = useMemo(
    () => directoryGroups(all, value, status, order, aliases),
    [all, value, status, order, aliases],
  );
  useLayoutEffect(() => {
    revealTab(tabs.current.querySelector("a[aria-current]"));
    if (!jump.current) return;
    const item = document.querySelector(
      '[data-reading-item="author-' + CSS.escape(jump.current) + '"]',
    );
    jump.current = null;
    if (!item) return;
    item.scrollIntoView({ block: "center", behavior: "instant" });
    if (!matchMedia("(prefers-reduced-motion: reduce)").matches)
      item.animate(
        [
          { backgroundColor: "color-mix(in srgb, var(--color-accent) 18%, transparent)" },
          { backgroundColor: "transparent" },
        ],
        { duration: 1600, easing: "ease-out" },
      );
  }, [status, all]);
  function revealTab(link) {
    if (!link) return;
    const strip = link.parentElement;
    const { left, right } = link.getBoundingClientRect();
    const bounds = strip.getBoundingClientRect();
    if (left < bounds.left || right > bounds.right)
      strip.scrollLeft += (left + right - bounds.left - bounds.right) / 2;
  }
  function update(set, next) {
    set(next);
    window.scrollTo({ top: 0, behavior: "instant" });
  }
  return (
    <>
      {additions.length > 0 && (
        <ReadingUpdates
          resource={{
            path: resource.path,
            notice: {
              label: "显示 " + additions.length + " 位作者",
              authors: additions.slice(0, 3),
            },
            accept() {
              const match = additions.find((a) => matchesAuthor(a, value, aliases));
              if (!match) setValue("");
              const first = match || additions[0];
              jump.current = first.id || first.handle;
              resource.accept(window.scrollY);
            },
          }}
        />
      )}
      <div className="sticky top-[53px] z-20 border-b border-line bg-canvas/95 backdrop-blur-md">
        <div className="flex h-16 items-center gap-2 pr-2 pl-4">
          <div className="flex h-11 min-w-0 flex-1 items-center gap-2 rounded-full border border-transparent bg-surface pr-1 pl-4 text-secondary focus-within:border-accent focus-within:bg-canvas">
            <Icon icon="lucide:search" size={17} />
            <input
              ref={search}
              type="search"
              className="h-full min-w-0 flex-1 bg-transparent text-base text-content outline-none placeholder:text-secondary sm:text-[15px] [&::-webkit-search-cancel-button]:hidden"
              placeholder="搜索用户名或昵称"
              aria-label="查找作者"
              autoComplete="off"
              value={value}
              onChange={(event) => update(setValue, event.target.value)}
            />
            {value && (
              <button
                type="button"
                aria-label="清空作者搜索"
                className={iconButton}
                onClick={() => {
                  update(setValue, "");
                  search.current.focus();
                }}
              >
                <Icon icon="lucide:circle-x" size={18} />
              </button>
            )}
          </div>
          <PostPopover
            name="作者排序"
            label={"作者排序，当前" + orders[order]}
            triggerClass="inline-flex h-11 shrink-0 items-center gap-1.5 rounded-full px-2 text-sm font-bold hover:bg-hover"
            trigger={
              <>
                <Icon icon="lucide:arrow-up-down" size={17} />
                {order === "posts" ? "帖数" : order === "az" ? "A–Z" : "Z–A"}
              </>
            }
          >
            {(close) =>
              Object.entries(orders).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  className={menuItem + " justify-between"}
                  aria-pressed={order === id}
                  onClick={() => {
                    close();
                    if (order !== id) update(changeOrder, id);
                  }}
                >
                  {label}
                  {order === id && <Icon icon="lucide:check" size={18} />}
                </button>
              ))
            }
          </PostPopover>
        </div>
        <div
          ref={tabs}
          onFocus={(event) => revealTab(event.target)}
          className="text-sm [&_a]:min-w-max [&_a]:px-3 [&_nav]:overflow-x-auto [&_nav]:[scrollbar-width:none]"
        >
          <Tabs
            label="作者来源状态"
            active={status}
            tabs={Object.entries(statuses)
              .filter(
                ([id]) =>
                  counts[id] ||
                  id === status ||
                  id === "suspended" ||
                  id === "protected",
              )
              .map(([id, label]) => [
                id,
                label + "（" + (counts[id] || 0) + "）",
                queryPath("/authors", {
                  remote:
                    id === "suspended"
                      ? "unavailable"
                      : id === "all"
                        ? null
                        : id,
                }),
              ])}
          />
        </div>
      </div>
      {letters.length ? (
        <div className="flex">
          <div className="min-w-0 flex-1">
            {letters.map((letter, i) => (
              <section key={letter}>
                {letter && (
                  <h2
                    ref={(element) => {
                      headings.current[i] = element;
                    }}
                    className="scroll-mt-[171px] px-4 pt-3 pb-1 text-[17px] font-extrabold"
                  >
                    {letter}
                  </h2>
                )}
                <ul>
                  {groups.get(letter).map((a) => (
                    <AuthorRow key={a.id || a.handle} a={a} />
                  ))}
                </ul>
              </section>
            ))}
          </div>
          {letters.length > 1 && (
            <AuthorIndex letters={letters} headings={headings} />
          )}
        </div>
      ) : (
        <Empty
          title={
            value.trim()
              ? "没有找到作者"
              : status === "suspended"
                ? "暂无已停用账号"
                : "暂无匹配的作者"
          }
          info={
            value.trim()
              ? "试试其他昵称或 @用户名。"
              : "切换到全部作者可查看完整列表。"
          }
        />
      )}
    </>
  );
}

export function Authors({ accounts, actions, filters }) {
  if (accounts.error)
    return <ErrorBox text={accounts.error} retry={actions.refresh} />;
  if (!accounts.data) return <Loading />;
  if (!accounts.data.accounts.length && !accounts.pending?.accounts?.length)
    return (
      <Empty
        title="还没有归档作者"
        info="导入帖子后，作者会出现在这里。"
        manage
      />
    );
  return <Directory all={accounts.data.accounts} remote={filters.remote} resource={accounts} />;
}

export function Profile({ id, profile, filters, revision, actions }) {
  const { admin, user } = useSession();
  const [panel, setPanel] = useState("all");
  const switchPanel = usePanelTabs(panel, setPanel, id + "/" + filters.kind);
  const { profile: region, dock } = useProfileDock(profile.data?.account?.id);
  // A stable UID can load in parallel with the header. Wait for the scoped
  // profile before rendering posts, or resolving a reused handle to its UID.
  const owner = profile.data?.account?.id ?? (/^[0-9]+$/.test(id) ? id : null);
  const feed = useFeedResource({
    section: "authors", filters, revision, id: profile.error ? null : owner,
  });
  if (profile.errorStatus === 404) {
    const external = /^\d+$/.test(id) ? null : publicProfile({ handle: id });
    return (
      <Empty
        title="暂无可查看的资料"
        info={
          <>
            你的归档中没有这个账号的可用资料。
            {external && (
              <a
                className="mt-4 block text-link hover:underline"
                href={external}
                target="_blank"
                rel="noopener noreferrer"
              >
                在 X 上查看 @{id}
              </a>
            )}
          </>
        }
      />
    );
  }
  if (profile.error)
    return <ErrorBox text={profile.error} retry={actions.refresh} />;
  if (!profile.data) return <Loading />;
  const a = profile.data.account;
  const banner = localMedia(a.banner);
  const xProfile = publicProfile(a);
  const about = () => switchPanel("about");
  const links = [
    ["original", "帖子", "panels-top-left"],
    ["reply", "回复", "message-circle"],
    ["repost", "转帖", "repeat-2"],
    ["article", "文章", "newspaper"],
    ["media", "媒体", "images"],
  ].map(([kind, label, icon]) => [
    kind,
    <>
      <Icon icon={"lucide:" + icon} size={19} className="min-[680px]:hidden" />
      <span
        className={
          kind === filters.kind ? "max-[679px]:ml-1.5" : "max-[679px]:sr-only"
        }
      >
        {label}
      </span>
    </>,
    // Keep a handle-based visit local even after the API resolves its numeric ID.
    queryPath("/authors/" + encodeURIComponent(id), { ...filters, kind }),
  ]);
  return (
    <>
      <section ref={region} aria-label="作者资料">
        <div data-profile-cover className="aspect-[5/2] w-full bg-outline">
          {banner && (
            <img src={banner} alt="" className="size-full object-cover" />
          )}
        </div>
        <div className="px-4 pb-4">
          <div className="flex items-start justify-between gap-2">
            <div
              className={
                "relative -mt-[12.5%] aspect-square w-1/4 shrink-0 overflow-hidden border-4 border-canvas bg-canvas " +
                (organizationAvatar(a) ? "rounded-[10%]" : "rounded-full")
              }
            >
              <Avatar author={a} large />
            </div>
            <div
              data-sync-anchor
              className="flex min-h-[52px] flex-wrap items-start justify-end gap-2 pt-3 max-[359px]:gap-1"
            >
              <PostPopover
                name="作者操作"
                label="更多作者操作"
                triggerClass={
                  iconButton + " border border-outline text-content"
                }
                trigger={<Icon icon="lucide:ellipsis" size={19} />}
              >
                {(close) => (
                  <>
                    <button
                      type="button"
                      className={menuItem}
                      onClick={() => {
                        close();
                        about();
                      }}
                    >
                      <Icon icon="lucide:info" />
                      关于此账号
                    </button>
                    <AnnotationActions author={a} close={close} open={switchPanel} />
                    <Link
                      className={menuItem}
                      href={queryPath("/search", { author: a.handle || a.id })}
                      prefetch={false}
                      onClick={close}
                    >
                      <Icon icon="lucide:search" />
                      搜索作者帖子
                    </Link>
                    {xProfile && (
                      <a
                        href={xProfile}
                        target="_blank"
                        rel="noopener noreferrer"
                        className={menuItem}
                        onClick={close}
                      >
                        <Icon icon="lucide:external-link" />在 X 上查看
                      </a>
                    )}
                  </>
                )}
              </PostPopover>
              <AuthorCleanupButton author={a} />
              {admin && <SyncControl author={a} {...actions} dock={dock} />}
            </div>
          </div>
          <h1 className="mt-4 text-xl leading-6 font-extrabold wrap-anywhere">
            <AuthorName author={a} wrap />
          </h1>
          {a.handle && <p className="text-secondary">@{a.handle}</p>}
          <AuthorSource a={a} viewing={filters.remote === "unavailable"} />
          {a.bio && (
            <p dir="auto" className="mt-3 whitespace-pre-wrap wrap-anywhere">
              <ProfileBio author={a} />
            </p>
          )}
          <ProfileFacts author={a} onAbout={about} />
          {(panel === "alias" || panel === "history") && (
            <AnnotationPanel
              key={a.id + panel}
              author={a}
              panel={panel}
              close={() => switchPanel("all")}
            />
          )}
          {panel === "about" && (
            <ProfileAbout
              author={a}
              region={region}
              close={() => switchPanel("all")}
            />
          )}
          {(admin || user.canExport) && (
            <AuthorExport key={a.id} author={a}>
              {admin && Array.isArray(actions.status.data?.targets) && a.handle && !hasSourceIssue(a) && (
                <CaptureSettings
                  profile
                  author={a}
                  notify={actions.notify}
                  target={actions.status.data.targets.find((t) =>
                    t.author?.id && a.id
                      ? t.author.id === a.id
                      : t.handle.toLowerCase() === a.handle.toLowerCase(),
                  )}
                />
              )}
            </AuthorExport>
          )}
        </div>
      </section>
      <div
        data-profile-tabs=""
        className="sticky top-[53px] z-20 border-b border-line bg-canvas/95 backdrop-blur-md max-[679px]:top-[calc(56px+env(safe-area-inset-top))] max-[679px]:[&_a[aria-current]]:flex-[1.7]"
      >
        <Tabs profile label="作者时间线" tabs={links} active={filters.kind} />
      </div>
      {filters.remote && (
        <h2 className="flex items-center gap-2 border-b border-line bg-surface px-4 py-3 font-bold">
          <Icon icon="lucide:archive" size={18} />
          原站不可用的帖子
        </h2>
      )}
      <div className="min-h-[calc(100dvh-107px)]">
        <FeedView
          {...feed}
          section="authors"
          id={a.id}
          filters={filters}
          retry={actions.refresh}
        />
      </div>
    </>
  );
}

const syncLabels = {
  ready: "排队中",
  syncing: "同步中",
  waiting: "等待同步",
  disabled: "已暂停",
  paused: "已暂停",
  dead_letter: "重试已用尽",
};

export function Sidebar({ section, filters, actions, accounts, open }) {
  const { admin, user } = useSession();
  const data = admin ? actions.status.data : null;
  const targets = data?.targets;
  const targetCount = data?.targetCount ?? targets?.length;
  const latest = data?.latest ?? targets
    ?.map((t) => t.lastSuccess)
    .filter(Boolean)
    .sort()
    .at(-1);
  const pending =
    data?.pending ??
    (data?.jobs?.filter((j) => ["leased", "ready"].includes(j.state)).length ||
      0);
  const container = "overflow-hidden rounded-2xl border border-line";
  const heading = "px-4 py-3 text-xl leading-6 font-extrabold";
  return (
    <aside
      aria-label="发现更多"
      className="sticky top-0 ml-[30px] hidden max-h-dvh w-[350px] shrink-0 flex-col gap-4 overflow-y-auto pb-8 [scrollbar-width:none] min-[1070px]:flex [&>*]:shrink-0"
    >
      {section !== "search" ? (
        <div className="sticky top-0 z-20 -mb-2 flex h-[57px] items-center bg-canvas">
          <SearchBox
            key={JSON.stringify(filters)}
            filters={filters}
            accounts={accounts}
          />
        </div>
      ) : (
        <div />
      )}
      {Array.isArray(targets) && section !== "crawl" && (
        <section className={container} aria-label="同步账号">
          <h2 className={heading}>同步账号</h2>
          {targets.length ? (
            <ul>
              {targets.slice(0, 3).map((target) => (
                <li key={target.handle}>
                  <Link
                    href={
                      target.author?.id
                        ? authorPath(target.author)
                        : queryPath("/search", {
                            author: target.handle,
                            kind: "all",
                          })
                    }
                    prefetch={false}
                    title={"查看 @" + target.handle + " 的本地帖子"}
                    className="flex items-center gap-3 px-4 py-3 transition-colors hover:bg-hover"
                  >
                    <AuthorIdentity
                      as="span"
                      author={target.author}
                      handle={target.handle}
                    >
                      <span className="block truncate text-[13px] leading-5 text-secondary">
                        {target.lastSuccess
                          ? "上次同步 " + dateLabel(target.lastSuccess)
                          : "暂无成功同步记录"}
                      </span>
                    </AuthorIdentity>
                    <span className="shrink-0 text-sm text-secondary">
                      {target.state === "waiting" && target.capturePolicy?.scheduled === false
                        ? "单次同步"
                        : syncLabels[target.state] || "状态未知"}
                    </span>
                  </Link>
                </li>
              ))}
            </ul>
          ) : (
            <p className="px-4 py-2 text-secondary">尚未添加同步账号</p>
          )}
          <Link
            href="/crawl"
            prefetch={false}
            className="block p-4 text-link hover:bg-hover"
          >
            管理同步账号{targetCount > 3 && "（" + targetCount + "）"}
          </Link>
        </section>
      )}
      {!admin ? (
        <section className={container}>
          <h2 className={heading}>我的归档</h2>
          <p className="px-4 pb-3 break-all text-secondary">{user.username}</p>
          <Link
            className="block px-4 py-3 text-link hover:bg-hover"
            href="/account-import"
          >
            X 绑定与导入
          </Link>
        </section>
      ) : section === "crawl" ? (
        <div id="crawl-performance" className={container + " empty:hidden"} />
      ) : (
        data && (
          <section className={container}>
            <h2 className={heading}>归档动态</h2>
            {[
              [
                "本地归档",
                data.posts.toLocaleString() + " 条帖子",
                "已归档 " + data.accounts + " 位作者",
                "/?collection=all&kind=all",
              ],
              [
                "媒体库",
                Number.isFinite(data.verifiedMedia)
                  ? data.verifiedMedia + " 个文件已校验"
                  : "查看媒体库",
                Number.isFinite(data.discoveredMedia - data.verifiedMedia)
                  ? Math.max(0, data.discoveredMedia - data.verifiedMedia) +
                    " 个文件尚未校验"
                  : "查看存储与校验情况",
                "/media",
              ],
              [
                "抓取队列",
                pending ? pending + " 个近期任务待处理" : "查看抓取任务",
                latest
                  ? "上次同步 " + dateLabel(latest)
                  : "查看来源和评论覆盖情况",
                "/crawl",
              ],
            ].map(([label, name, info, url]) => (
              <Link
                key={label}
                href={url}
                prefetch={false}
                className="block px-4 py-3 leading-5 transition-colors hover:bg-hover"
              >
                <span className="block text-[13px] leading-4 text-secondary">
                  {label}
                </span>
                <b className="my-0.5 block">{name}</b>
                <span className="block text-[13px] leading-4 text-secondary">
                  {info}
                </span>
              </Link>
            ))}
            {data.mediaProgress?.failed > 0 && (
              <button onClick={() => open("stats")}
                className="w-full px-4 py-2 text-left text-sm font-semibold text-danger hover:bg-hover">
                {data.mediaProgress.failed} 项媒体保存失败 · 查看原因
              </button>
            )}
            <button
              onClick={() => open("stats")}
              className="w-full p-4 text-left text-link hover:bg-hover"
            >
              查看统计
            </button>
          </section>
        )
      )}
      <footer className="flex flex-wrap gap-x-3 gap-y-1 px-4 text-[13px] leading-4 text-secondary">
        {admin && (
          <Link className="hover:underline" href="/manage" prefetch={false}>
            导入与整理
          </Link>
        )}
        <Link className="hover:underline" href="/crawl" prefetch={false}>
          {admin ? "抓取队列" : "我的抓取"}
        </Link>
        <button className="hover:underline" onClick={() => open("settings")}>
          外观与快捷键
        </button>
        <span>备份站 · 独立本地归档</span>
      </footer>
    </aside>
  );
}
