"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import Icon from "./Icon";
import { AuthorName } from "./Shared";
import { Feed, PostDetail } from "./Timeline";
import { Crawl } from "./Crawl";
import Exports from "./Exports";
import { Manage } from "./Manage";
import { InlineCleanupProvider } from "./InlineCleanup";
import StorageUsage from "./StorageUsage";
import { useResource, queryPath } from "./client";
import { hasPreviousView, switchTab } from "./reading-position";
import { useReadingHistory } from "./useViewMemory";
import { useReaderMotion } from "./useReaderMotion";
import { useReadingResource } from "./useReadingResource";
import { iconButton } from "./styles";
import { ArchiveDialog } from "./ArchiveDialog";
import { AccountAvatar } from "./AccountIdentity";
import { AccountSwitcher } from "./AccountSwitcher";
import Settings from "./ReaderSettings";
import Summary from "./ArchiveSummary";
import { Navigation, Drawer, Composer, Logo, home } from "./Navigation";
import { Authors, Profile, SearchBox, Sidebar, Tabs } from "./Discover";
import MobileProfileBar from "./MobileProfileBar";
import { useSession } from "./SessionGate";
import { Users, MyCaptures, Restricted } from "./Accounts";
import AccountImport from "./AccountImport";

const titles = {
  authors: "归档作者",
  posts: "帖子",
  crawl: "抓取管理",
  exports: "离线包",
  manage: "管理归档",
  likes: "喜欢",
  bookmarks: "书签",
  media: "媒体库",
  search: "探索",
  users: "用户管理",
  "account-import": "X 绑定与导入",
};
// A document referrer says nothing about the previous client-side route.
function hasReaderHistory() {
  const navigation = window.navigation;
  if (!navigation?.currentEntry) {
    // Plain HTTP and older browsers may not expose the Navigation API.
    return history.length > 1 && hasPreviousView();
  }
  const entry = navigation.entries()[navigation.currentEntry.index - 1];
  if (!entry?.sameDocument || !entry.url) return false;
  const previous = new URL(entry.url);
  const route = previous.pathname.split("/")[1];
  return (
    previous.origin === location.origin &&
    (!route || Object.hasOwn(titles, route))
  );
}

function TopBar({
  section,
  id,
  filters,
  profile,
  accounts,
  open,
  drawerButton,
  drawerOpen,
}) {
  const router = useRouter();
  const author = profile.data?.account;
  const { user, admin } = useSession();
  const mobileButton = iconButton + " text-content min-[680px]:hidden";
  const search = section === "search";
  const back = (
    <Link
      className={iconButton + " mr-3 text-content"}
      aria-label="返回时间线"
      href={home}
      onNavigate={(e) => {
        if (!hasReaderHistory()) return;
        e.preventDefault();
        router.back();
      }}
    >
      <Icon icon="lucide:arrow-left" />
    </Link>
  );
  const drawer = (
    <button
      aria-label="打开导航"
      aria-haspopup="dialog"
      aria-expanded={drawerOpen}
      className={mobileButton}
      ref={drawerButton}
      onClick={() => open("drawer")}
    >
      <AccountAvatar account={user} small />
    </button>
  );
  const settings = (
    <button
      className={mobileButton}
      aria-label="设置"
      onClick={() => open("settings")}
    >
      <Icon icon="lucide:settings" />
    </button>
  );
  const following = filters.following === "1";
  const onProfile = section === "authors" && id && author;
  return (
    <>
      {onProfile && <MobileProfileBar {...{ author, back, drawer }} />}
      <header
        className={
          "sticky top-0 z-30 bg-canvas/85 backdrop-blur-md" +
          (onProfile ? " max-[679px]:hidden" : "") +
          (section === "users" && admin ? " min-[920px]:hidden" : "")
        }
      >
        {!section ? (
          <>
            <div className="flex h-[53px] items-center justify-between px-3 min-[680px]:hidden">
              {drawer}
              <Logo small />
              {settings}
            </div>
            <div className="flex items-center border-b border-line">
              <Tabs
                label="归档集合"
                active={following ? "following" : "all"}
                tabs={[
                  ["all", "为你推荐", home],
                  ["following", "正在关注", "/?following=1"],
                ]}
              />
              <button
                className="grid size-[53px] place-items-center text-secondary transition-colors hover:bg-content/10"
                aria-label="筛选条件"
                aria-haspopup="dialog"
                title="筛选和排列顺序"
                onClick={() =>
                  document.getElementById("feed-filters")?.showModal()
                }
              >
                <Icon icon="lucide:plus" size={18} strokeWidth={1.6} />
              </button>
            </div>
          </>
        ) : (
          <div
            className={
              "flex h-[53px] items-center gap-1 px-2 " +
              (id && section === "authors" ? "" : "border-b border-line")
            }
          >
            {back}
            {search ? (
              <SearchBox
                key={JSON.stringify(filters)}
                filters={filters}
                scoped
                accounts={accounts}
              />
            ) : (
              <div className="min-w-0 flex-1">
                <div
                  role={author ? undefined : "heading"}
                  aria-level={author ? undefined : 1}
                  className="truncate text-xl leading-6 font-extrabold"
                >
                  {author?.name ? (
                    <AuthorName author={author} />
                  ) : !admin && section === "crawl" ? (
                    "我的抓取"
                  ) : (
                    titles[section]
                  )}
                </div>
                {typeof author?.count === "number" && (
                  <div className="text-[13px] leading-4 text-secondary">
                    {author.count.toLocaleString()} 帖子
                  </div>
                )}
              </div>
            )}
            {search ? (
              settings
            ) : (
              <>
                {!["manage", "crawl", "exports", "users"].includes(section) && (
                  <Link
                    aria-label="搜索归档"
                    className={iconButton + " text-content"}
                    href={queryPath("/search", { author: author?.handle })}
                  >
                    <Icon icon="lucide:search" size={19} />
                  </Link>
                )}
                {!onProfile && drawer}
              </>
            )}
          </div>
        )}
      </header>
    </>
  );
}

function BookmarkNotice() {
  const [notice, setNotice] = useState(null);
  useEffect(() => {
    let timer;
    function show(event) {
      clearTimeout(timer);
      setNotice({ added: event.detail });
      timer = setTimeout(() => setNotice(null), event.detail ? 3200 : 2000);
    }
    window.addEventListener("archive-bookmark", show);
    return () => {
      clearTimeout(timer);
      window.removeEventListener("archive-bookmark", show);
    };
  }, []);
  if (!notice) return null;
  return (
    <div
      key={String(notice.added)}
      role="status"
      className="archive-toast pointer-events-none fixed top-[calc(14px+env(safe-area-inset-top))] left-1/2 z-50 w-max max-w-[calc(100vw-32px)] -translate-x-1/2 rounded-2xl bg-[#39424c]/85 p-2 text-white shadow-[0_6px_24px_#0003] backdrop-blur-xl min-[680px]:top-auto min-[680px]:bottom-9 min-[680px]:flex min-[680px]:items-center min-[680px]:rounded-xl min-[680px]:bg-[#067bbe]"
    >
      <span className="flex items-center gap-2 px-2 py-1.5 font-medium">
        <Icon
          icon={notice.added ? "lucide:circle-check" : "lucide:bookmark-x"}
          size={19}
        />
        {notice.added ? "帖子已添加到你的书签" : "帖子已从你的书签中移除"}
      </span>
      {notice.added && (
        <Link
          className="pointer-events-auto mt-1 block rounded-lg bg-white/15 px-2 py-2 text-center text-sm font-bold hover:bg-white/25 min-[680px]:mt-0"
          href="/bookmarks"
          onClick={() => setNotice(null)}
        >
          查看书签
        </Link>
      )}
    </div>
  );
}

const sidebarQuery = "(min-width: 1070px)";
const hasSidebar = () => window.matchMedia(sidebarQuery).matches;
const noSidebar = () => false;
function observeSidebar(listener) {
  const query = window.matchMedia(sidebarQuery);
  query.addEventListener("change", listener);
  return () => query.removeEventListener("change", listener);
}

export default function Reader({ section, id, filters }) {
  const { user, admin, capture } = useSession();
  const directory = admin && section === "users";
  const router = useRouter();
  const scope = JSON.stringify([section, id, filters]);
  useReadingHistory(scope);
  useLayoutEffect(() => {
    setDialog(null);
    notify("");
  }, [scope]);
  const layer = useReaderMotion(section && scope, hasReaderHistory);
  const [revision, setRevision] = useState(0);
  const [statusRevision, setStatusRevision] = useState(0);
  const [cleanupRevision, setCleanupRevision] = useState(0);
  const onRemoved = useCallback(() => setCleanupRevision((n) => n + 1), []);
  const [dialog, setDialog] = useState(null);
  // Each opening owns its close callback, even if a pending capture finishes later.
  const trigger = useRef(null);
  const drawerButton = useRef(null);
  const open = useCallback((name, initialPage) => {
    if (name === "drawer") {
      if (!drawerButton.current?.offsetWidth) return;
      drawerButton.current.focus({ preventScroll: true });
      if (!history.state?.archiveDrawer)
        history.pushState({ ...history.state, archiveDrawer: true }, "");
    }
    if (name === "stats") setStatusRevision((r) => r + 1);
    trigger.current = document.activeElement;
    setDialog({ name, initialPage });
  }, []);
  useLayoutEffect(() => {
    if (dialog) return;
    trigger.current?.focus({ preventScroll: true });
    trigger.current = null;
  }, [dialog]);
  const close = useCallback(
    () => setDialog((current) => (current === dialog ? null : current)),
    [dialog],
  );
  const [message, notify] = useState("");
  const refresh = useCallback(() => setRevision((x) => x + 1), []);
  const sidebar = useSyncExternalStore(observeSidebar, hasSidebar, noSidebar);
  const statusPath = !admin ? null
    : section === "manage" ? "/status"
    : dialog?.name === "stats" || (sidebar && !directory && section !== "crawl")
      ? "/status?summary=sidebar" : null;
  const status = useResource(statusPath, revision + statusRevision + cleanupRevision, true);
  const profileAdmin = admin && section === "authors" && Boolean(id);
  useEffect(() => {
    if (!statusPath && !profileAdmin) return;
    let timer;
    function schedule() {
      clearTimeout(timer);
      if (!document.hidden)
        timer = setTimeout(update, dialog?.name === "stats" ? 10000 : 40000);
    }
    function update() {
      if (!document.hidden) setStatusRevision((r) => r + 1);
      schedule();
    }
    schedule();
    document.addEventListener("visibilitychange", update);
    window.addEventListener("archive-updated", update);
    return () => {
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", update);
      window.removeEventListener("archive-updated", update);
    };
  }, [statusPath, profileAdmin, dialog?.name]);
  const listingAuthors = section === "authors" && !id;
  const accounts = useReadingResource(
    listingAuthors ? "/accounts" : null,
    revision + cleanupRevision,
    listingAuthors,
  );
  const profile = useReadingResource(
    section === "authors" && id ? "/accounts/" + encodeURIComponent(id) : null,
    revision + cleanupRevision,
  );
  const owner = profile.data?.account?.id ?? (/^[0-9]+$/.test(id) ? id : null);
  const control = useResource(
    profileAdmin && owner && !profile.error
      ? "/status?summary=target&owner=" + encodeURIComponent(owner) : null,
    revision + statusRevision + cleanupRevision,
    true,
  );
  const actions = { refresh, status, notify };
  const gesture = useRef(null);
  useEffect(() => {
    if (!message) return;
    const t = setTimeout(() => notify(""), 4000);
    return () => clearTimeout(t);
  }, [message]);
  useEffect(() => {
    const collection = ["likes", "bookmarks", "media"].includes(section)
      ? section
      : !section
        ? "all"
        : null;
    if (collection)
      document.cookie =
        "archive_collection=" +
        collection +
        "; Path=/; Max-Age=31536000; SameSite=Strict";
    function shortcut(e) {
      if (
        e.defaultPrevented ||
        e.isComposing ||
        e.metaKey ||
        e.ctrlKey ||
        e.altKey ||
        e.repeat ||
        document.querySelector("dialog[open]") ||
        e.target.closest("input,textarea,select,[contenteditable=true]")
      )
        return;
      if (e.key === "/") {
        e.preventDefault();
        const box = [...document.querySelectorAll("input[type=search]")].find(
          (el) => el.offsetWidth,
        );
        if (box) box.focus();
        else router.push("/search");
      }
      if (e.key === "n" && capture) {
        e.preventDefault();
        open("capture");
      }
      if (e.key === "?") {
        e.preventDefault();
        open("settings");
      }
    }
    function restoreDrawer() {
      if (
        history.state?.archiveDrawer &&
        !document.querySelector("dialog[open]") &&
        !matchMedia("(min-width: 680px)").matches
      )
        open("drawer");
    }
    window.addEventListener("popstate", restoreDrawer);
    window.addEventListener("keydown", shortcut);
    return () => {
      window.removeEventListener("popstate", restoreDrawer);
      window.removeEventListener("keydown", shortcut);
    };
  }, [section, router, open, capture]);
  function done(text) {
    notify(text);
    setStatusRevision((r) => r + 1);
  }
  function swipe(e) {
    const start = gesture.current;
    gesture.current = null;
    if (
      !start ||
      !e.changedTouches.length ||
      e.touches.length ||
      window.getSelection()?.toString()
    )
      return;
    const end = e.changedTouches[0],
      dx = end.clientX - start.clientX;
    if (
      Math.abs(dx) > 70 &&
      Math.abs(dx) > 2 * Math.abs(end.clientY - start.clientY)
    ) {
      if (dx < 0 && filters.following !== "1")
        switchTab(router, "/?following=1");
      if (dx > 0 && filters.following === "1") switchTab(router, home, true);
      else if (dx > 0 && start.clientX >= 20 && start.clientX <= 72)
        open("drawer");
    }
  }
  return (
    <InlineCleanupProvider
      scope={scope}
      focusedId={section === "posts" ? id : null}
      onRemoved={onRemoved}
    >
      <div className="mx-auto flex min-h-dvh w-full justify-center overflow-x-clip min-[1070px]:pr-2.5">
        <a
          className="fixed -top-16 z-50 rounded bg-content px-3 py-2 text-canvas focus:top-2"
          href="#reading"
        >
          跳到正文
        </a>
        <Navigation section={section} id={id} open={open} />
        <BookmarkNotice />
        <div
          ref={layer}
          data-reading-layer=""
          className={
            "min-h-dvh w-full min-w-0 border-line bg-canvas pb-[calc(80px+env(safe-area-inset-bottom))] min-[600px]:border-x min-[680px]:pb-16 " +
            (directory
              ? "max-w-[600px] min-[920px]:max-w-[960px] min-[920px]:pb-0"
              : "max-w-[600px]")
          }
          onTouchStart={(e) => {
            gesture.current =
              !section &&
              e.touches.length === 1 &&
              !e.target.closest(
                "dialog,button,input,video,textarea,select,[data-count],[contenteditable=true]",
              )
                ? e.touches[0]
                : null;
          }}
          onTouchMove={(e) => {
            const start = gesture.current;
            if (
              start &&
              (e.touches.length !== 1 ||
                Math.abs(e.touches[0].clientY - start.clientY) > 50)
            )
              gesture.current = null;
          }}
          onTouchEnd={swipe}
          onTouchCancel={() => {
            gesture.current = null;
          }}
        >
          {(!directory || !id) && (
            <TopBar
              {...{ section, id, filters, profile, accounts, open }}
              drawerButton={drawerButton}
              drawerOpen={dialog?.name === "drawer"}
            />
          )}
          <main
            key={JSON.stringify([section, id])}
            id="reading"
            className="min-w-0 focus:outline-none"
            tabIndex={-1}
          >
            {!section && capture && <Composer done={done} />}
            {admin && section === "media" && (
              <StorageUsage
                revision={revision + cleanupRevision + statusRevision}
              />
            )}
            {!admin && (section === "exports" ? !user.canExport : ["manage", "users"].includes(section)) ? (
              <Restricted />
            ) : section === "users" ? (
              <Users id={id} />
            ) : section === "account-import" ? (
              <AccountImport user={user} onChange={refresh} />
            ) : section === "crawl" ? (
              admin ? (
                <Crawl onChange={() => setStatusRevision((r) => r + 1)} />
              ) : (
                <MyCaptures revision={statusRevision} done={done} />
              )
            ) : section === "exports" ? (
              <Exports />
            ) : section === "manage" ? (
              <Manage status={status} refresh={refresh} />
            ) : section === "authors" ? (
              id ? (
                <Profile {...{ id, profile, filters, revision }} actions={{ ...actions, status: control }} />
              ) : (
                <Authors {...{ accounts, actions, filters }} />
              )
            ) : section === "posts" ? (
              <PostDetail
                id={id}
                eventId={filters.eventId}
                revision={revision}
                retry={refresh}
              />
            ) : (
              <Feed
                section={section}
                filters={filters}
                revision={revision}
                retry={refresh}
              />
            )}
          </main>
        </div>
        {!directory && (
          <Sidebar {...{ section, id, filters, actions, accounts, open }} />
        )}
        {dialog?.name === "drawer" && <Drawer {...{ section, open, close }} />}
        {capture && dialog?.name === "capture" && (
          <ArchiveDialog name="备份帖子" close={close}>
            <Composer
              modal
              done={(text) => {
                close();
                done(text);
              }}
            />
          </ArchiveDialog>
        )}
        {dialog?.name === "switcher" && (
          <AccountSwitcher
            anchor={dialog.initialPage}
            close={close}
            open={open}
          />
        )}
        {dialog?.name === "settings" && (
          <Settings close={close} initialPage={dialog.initialPage} />
        )}
        {admin && dialog?.name === "stats" && (
          <Summary
            revision={statusRevision + cleanupRevision}
            status={status}
            retry={refresh}
            close={close}
          />
        )}
        {message && (
          <div
            role="status"
            className="archive-toast fixed bottom-24 left-1/2 z-50 flex w-max max-w-[94vw] -translate-x-1/2 items-center gap-4 rounded-lg bg-[#0076bc] px-4 py-3 text-white shadow-lg min-[680px]:bottom-10"
          >
            <span className="wrap-anywhere">{message}</span>
            <Link
              className="shrink-0 font-bold hover:underline"
              onClick={() => notify("")}
              href="/crawl"
            >
              {admin ? "查看队列" : "我的抓取"}
            </Link>
          </div>
        )}
      </div>
    </InlineCleanupProvider>
  );
}
