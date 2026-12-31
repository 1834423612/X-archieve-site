"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  memo,
  useMemo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import Icon from "./Icon";
import { previewText, textParts, threadReplyText } from "./post-text.mjs";
import Share from "./Share";
import { actionIcon, PostMenu } from "./PostMenus";
import { AuthorCard, AuthorHover, AuthorLink } from "./AuthorCard";
import { postAuthor, postByline, postEventUrl, postUrl, RepostHeader } from "./Repost";
import {
  readFeed,
  saveFeed,
  forgetPosts,
  openPost,
  prunePages,
  switchTab,
} from "./reading-position";
import { useConfirmedMarks, usePostMarks } from "./usePostMarks";
import { useSession } from "./SessionGate";
import { PostCleanupButton, selectionEvents, useInlineCleanup } from "./InlineCleanup";
import { useViewState } from "./useViewMemory";
import { rememberPostOrigin, revealPost } from "./useReaderMotion";
import { useReadingResource } from "./useReadingResource";
import ReadingUpdates from "./ReadingUpdates";
import {
  button,
  field,
  iconButton,
  muted,
  primary,
  dialogStyle,
  textButton,
} from "./styles";
import { api, dateLabel, mutate, queryPath, useResource } from "./client";
import {
  AuthorName,
  Avatar,
  Empty,
  ErrorBox,
  Loading,
  UnavailableReply,
} from "./Shared";
import MediaGrid, { TimelineMedia } from "./MediaGrid";
import PostPoll from "./PostPoll";
import ReplyPages from "./ReplyPages";

const related =
  "inline-flex items-center gap-1.5 py-1 text-[13px] text-link hover:underline";
const authorUrl = (id) => "/authors/" + encodeURIComponent(id);
const emptyLabels = {
  bookmarks: ["还没有书签", "点击帖子下方的书签图标，保存稍后想读的内容。"],
  likes: ["还没有喜欢的帖子", "点击帖子下方的爱心，可以在这里再次找到它。"],
  media: ["还没有归档媒体", "导入包含图片或视频的帖子后，可在这里浏览。"],
  authors: ["还没有这位作者的帖子", "已归档的作者内容会显示在这里。"],
};

function hasFilters(section, filters) {
  const defaultKind = !section && filters.kind === "original";
  return !!(
    filters.q ||
    filters.remote ||
    filters.author ||
    filters.since ||
    filters.until ||
    (filters.kind && !defaultKind)
  );
}

function Filters({ section, id, filters, total, loading, grid, setGrid }) {
  const router = useRouter();
  const dialog = useRef(null);
  const path = section === "authors" ? authorUrl(id) : "/" + section;
  function update(values) {
    const next = { ...filters, ...values };
    if (section === "authors") next.kind ||= "all";
    if (section === "") {
      next.collection = "all";
      next.kind ||= "all";
      if (Object.hasOwn(values, "kind"))
        document.cookie =
          "archive_timeline_kind=" +
          (values.kind || "all") +
          "; Path=/; Max-Age=31536000; SameSite=Strict";
    }
    dialog.current.close();
    switchTab(router, queryPath(path, next));
  }
  const active = hasFilters(section, filters);
  const showBar = Boolean(section || active);
  const resultCount = (
    <span
      role="status"
      className="min-w-0 flex-1 truncate text-[13px] text-secondary"
    >
      {loading
        ? "读取中…"
        : typeof total === "number"
          ? total.toLocaleString() + " 条结果"
          : total}
      {filters.q && section !== "search" && " · " + filters.q}
    </span>
  );
  const sorting = (
    <>
      <option value="latest">最新在前</option>
      <option value="oldest">最早在前</option>
      <option value="archived">最近归档</option>
    </>
  );
  return (
    <>
      {showBar && (
        <div
          id={section === "authors" ? "profile-filters" : undefined}
          className="flex h-11 items-center gap-1 border-b border-line pr-2 pl-4 text-[13px] text-secondary"
        >
          {resultCount}
          {setGrid && (
            <button
              className={iconButton}
              aria-label={grid ? "切换到列表" : "切换到网格"}
              onClick={() => setGrid(!grid)}
            >
              <Icon icon={grid ? "lucide:list" : "lucide:grid-3x3"} size={17} />
            </button>
          )}
          <label className="relative inline-flex min-h-9 items-center rounded-full px-2 transition-colors hover:bg-surface">
            <select
              aria-label="排列顺序"
              className="cursor-pointer appearance-none bg-transparent py-2 pr-5 text-[13px] font-bold text-content [&>option]:bg-canvas"
              value={filters.sort || "latest"}
              onChange={(e) => update({ sort: e.target.value })}
            >
              {sorting}
            </select>
            <Icon
              className="pointer-events-none absolute right-2"
              icon="lucide:chevron-down"
              size={15}
            />
          </label>
          {section && (
            <button
              className={actionIcon + (active ? " text-accent" : "")}
              aria-label="筛选条件"
              title="筛选条件"
              aria-haspopup="dialog"
              onClick={() => dialog.current.showModal()}
            >
              <Icon icon="lucide:sliders-horizontal" size={17} />
            </button>
          )}
        </div>
      )}
      <dialog
        id="feed-filters"
        ref={dialog}
        aria-label="筛选条件"
        className={dialogStyle}
        onClick={(event) => {
          if (event.target !== dialog.current) return;
          const b = event.currentTarget.getBoundingClientRect();
          if (
            event.clientX < b.left ||
            event.clientX > b.right ||
            event.clientY < b.top ||
            event.clientY > b.bottom
          )
            dialog.current.close();
        }}
      >
        <div className="mb-5 flex items-center gap-3">
          <button
            className={iconButton}
            aria-label="关闭筛选"
            onClick={() => dialog.current.close()}
          >
            <Icon icon="lucide:x" />
          </button>
          <h2 className="text-xl font-bold">筛选条件</h2>
          {resultCount}
        </div>
        <form
          className="grid grid-cols-2 gap-4 text-sm text-secondary max-[380px]:grid-cols-1 [&>label]:min-w-0"
          onSubmit={(e) => {
            e.preventDefault();
            const values = Object.fromEntries(new FormData(e.currentTarget));
            if (values.since && values.until && values.since > values.until) {
              const until = e.currentTarget.elements.until;
              until.setCustomValidity("结束日期不能早于起始日期");
              until.reportValidity();
              return;
            }
            if (values.sort === "latest") values.sort = "";
            values.q = values.q.trim();
            if (values.author) values.author = values.author.trim();
            update(values);
          }}
          onChange={(e) => e.currentTarget.elements.until.setCustomValidity("")}
        >
          <label className="col-span-full">
            排列顺序
            <select
              name="sort"
              className={field}
              defaultValue={filters.sort || "latest"}
            >
              {sorting}
            </select>
          </label>
          <label className="col-span-full">
            {section === "authors"
              ? "在此作者的归档中搜索"
              : "在当前列表中搜索"}
            <input
              name="q"
              className={field}
              defaultValue={filters.q}
              placeholder="关键词或话题"
            />
          </label>
          {section !== "authors" && (
            <label className={section === "media" ? "col-span-full" : ""}>
              作者
              <input
                name="author"
                className={field}
                defaultValue={filters.author}
                placeholder="@用户名"
              />
            </label>
          )}
          {section === "authors" && (
            <label className="col-span-full">
              原站状态
              <select
                name="remote"
                className={field}
                defaultValue={filters.remote || ""}
              >
                <option value="">全部备份</option>
                <option value="unavailable">原站不可用</option>
              </select>
            </label>
          )}
          {section !== "media" && (
            <label className={section === "authors" ? "col-span-full" : ""}>
              内容类型
              <select
                name="kind"
                className={field}
                defaultValue={filters.kind || ""}
              >
                <option value="">全部内容</option>
                <option value="original">原创</option>
                <option value="reply">回复</option>
                <option value="repost">转帖</option>
                <option value="article">文章</option>
                <option value="media">媒体</option>
              </select>
            </label>
          )}
          <label>
            起始日期
            <input
              name="since"
              type="date"
              className={field}
              defaultValue={filters.since}
            />
          </label>
          <label>
            结束日期
            <input
              name="until"
              type="date"
              className={field}
              defaultValue={filters.until}
            />
          </label>
          <div className="col-span-full mt-2 flex items-center justify-between">
            <button
              className={textButton}
              type="button"
              onClick={() =>
                update({
                  q: "",
                  author: "",
                  remote: "",
                  kind: "",
                  since: "",
                  until: "",
                  sort: "",
                })
              }
            >
              清除筛选
            </button>
            <button className={primary} type="submit">
              应用筛选
            </button>
          </div>
        </form>
      </dialog>
    </>
  );
}

function shortDate(value) {
  if (!value || Number.isNaN(Date.parse(value))) return "日期未知";
  const d = new Date(value),
    now = new Date(),
    seconds = Math.floor((now - d) / 1000);
  if (seconds >= 0 && seconds < 60) return "刚刚";
  if (seconds >= 60 && seconds < 3600)
    return Math.floor(seconds / 60) + " 分钟前";
  if (seconds >= 3600 && seconds < 86400)
    return Math.floor(seconds / 3600) + " 小时前";
  return new Intl.DateTimeFormat("zh-CN", {
    ...(d.getFullYear() !== now.getFullYear() ? { year: "numeric" } : {}),
    month: "short",
    day: "numeric",
  }).format(d);
}

function PostText({ text, detail, itemId }) {
  const [expanded, setExpanded] = useViewState("expanded-" + itemId, false);
  const summary = detail ? text : previewText(text);
  const shown = expanded ? text : summary;
  return (
    <>
      <p
        dir="auto"
        className={
          "whitespace-pre-wrap wrap-anywhere " +
          (detail
            ? "text-[length:calc(17px+var(--reading-adjust,0px))] leading-[calc(24px+var(--reading-adjust,0px))]"
            : "text-[length:calc(15px+var(--reading-adjust,0px))] leading-[calc(20px+var(--reading-adjust,0px))]")
        }
      >
        {textParts(shown).map(({ value, href }, i) =>
          href ? (
            <Link
              key={i}
              prefetch={false}
              className="text-link hover:underline"
              href={href}
            >
              {value}
            </Link>
          ) : (
            value
          ),
        )}
        {shown.length < text.length && "…"}
      </p>
      {summary.length < text.length && (
        <button
          className="block text-[15px] leading-5 text-link hover:underline"
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
        >
          {expanded ? "收起" : "显示更多"}
        </button>
      )}
    </>
  );
}

const postStates = {
  deleted: "X 已删除原帖",
  restricted: "X 已限制访问",
  unavailable: "原帖在 X 暂不可见",
};

function PostSource({ post, tile = false, detail = false }) {
  if (!Object.hasOwn(postStates, post.remoteState)) return null;
  const label = postStates[post.remoteState];
  if (tile)
    return (
      <span className="pointer-events-none absolute top-1 left-1 rounded bg-black/75 px-1 py-0.5 text-[11px] font-medium text-white">
        {label}
      </span>
    );
  return (
    <div className="my-1.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[13px] leading-5 text-secondary">
      <span
        className="inline-flex items-center gap-1 rounded-full bg-surface px-2 py-0.5 text-xs"
        title={
          post.remoteObservedAt
            ? "核对于 " + dateLabel(post.remoteObservedAt, true)
            : undefined
        }
      >
        <Icon icon="lucide:archive" size={13} />
        {label}
      </span>
      {detail && post.remoteObservedAt && (
        <time dateTime={post.remoteObservedAt}>
          核对于 {dateLabel(post.remoteObservedAt, true)}
        </time>
      )}
    </div>
  );
}

function Quote({ id, known }) {
  const removed = useInlineCleanup()?.isRemoved(id);
  const ref = useRef(null);
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    if (known !== undefined) return;
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (!entry.isIntersecting) return;
        observer.disconnect();
        setVisible(true);
      },
      { rootMargin: "240px" },
    );
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, [known]);
  const { data, error } = useResource(
    visible && !removed && known === undefined ? postUrl(id) : null,
  );
  const quoted = removed ? null : known === undefined ? data?.post : known;
  const byline = postByline(quoted);
  const unavailable = removed || error || known === null;
  const text = quoted?.text || quoted?.article || "";
  const summary = previewText(text);
  return (
    <div
      ref={ref}
      className="relative mt-3 overflow-hidden rounded-2xl border border-outline transition-[background-color,box-shadow] duration-200 hover:bg-content/[0.03] focus-within:bg-content/[0.03]"
    >
      {unavailable ? (
        <p className="bg-surface p-3 text-[15px] leading-5 text-secondary">
          {removed || known === null
            ? "引用的帖子不可用"
            : "暂时无法读取引用的帖子"}
        </p>
      ) : (
        <Link
          href={postUrl(id)}
          prefetch={false}
          aria-label="查看引用的帖子"
          className="block p-3 text-[15px] leading-5 focus-visible:-outline-offset-4"
        >
          {quoted ? (
            <>
              <RepostHeader post={quoted} compact embedded />
              <div className="flex h-6 items-center gap-1 pr-8 text-secondary">
                <AuthorHover author={byline.author} className="inline-flex min-w-0 items-center gap-1">
                  <span className="shrink-0 [&>span]:size-6! [&>span]:text-xs!">
                    <Avatar author={byline.author} small />
                  </span>
                  <b className="min-w-0 truncate text-content">
                    <AuthorName author={byline.author} />
                  </b>
                </AuthorHover>
                {byline.author.handle && (
                  <span className="min-w-0 truncate">
                    @{byline.author.handle}
                  </span>
                )}
                {byline.createdAt && (
                  <time
                    className="shrink-0 max-[390px]:hidden"
                    dateTime={byline.createdAt}
                    title={dateLabel(byline.createdAt, true)}
                  >
                    · {shortDate(byline.createdAt)}
                  </time>
                )}
              </div>
              <PostSource post={quoted} />
              {text && (
                <p
                  dir="auto"
                  className="mt-1 line-clamp-5 whitespace-pre-wrap wrap-anywhere"
                >
                  {textParts(summary).map(({ value, href }, i) =>
                    href ? (
                      <span key={i} className="text-link">
                        {value}
                      </span>
                    ) : (
                      value
                    ),
                  )}
                  {summary.length < text.length && "…"}
                </p>
              )}
            </>
          ) : (
            <span className="flex items-center gap-2 text-secondary">
              <Icon icon="lucide:quote" size={16} />
              查看引用的帖子
            </span>
          )}
        </Link>
      )}
      {quoted?.poll && (
        <div className="relative -mt-3 px-3 pb-3 pt-px">
          <Link
            href={postUrl(id)}
            prefetch={false}
            tabIndex={-1}
            aria-label="查看引用的投票"
            className="absolute inset-0 z-[1]"
          />
          <PostPoll poll={quoted.poll} postId={quoted.id} />
        </div>
      )}
      {quoted && <PostCleanupButton post={quoted} quoted />}
      {!!quoted?.media?.length && (
        <div className="[&>div]:mt-0! [&>div>button]:rounded-none! [&>div>[role=group]]:rounded-none!">
          <MediaGrid
            post={quoted}
            items={quoted.media}
            canBlock={!quoted.repostAuthor && Boolean(quoted.author.id)}
          />
        </div>
      )}
    </div>
  );
}

const countLabel = (n) =>
  n >= 10000
    ? new Intl.NumberFormat("zh-CN", {
        notation: "compact",
        maximumFractionDigits: 1,
      }).format(n)
    : n.toLocaleString("zh-CN");

function SnapshotCount({ value, label }) {
  return Number.isSafeInteger(value) && value > 0 ? (
    <span
      title={"抓取时的" + label + "数 " + value.toLocaleString("zh-CN")}
      className="ml-1 whitespace-nowrap text-[13px] tabular-nums max-[375px]:text-xs"
    >
      {value >= 1000 ? (
        <>
          <span className="max-[380px]:hidden @max-[432px]/metrics:hidden">{countLabel(value)}</span>
          <span className="hidden max-[380px]:inline @max-[432px]/metrics:inline">
            {new Intl.NumberFormat("en", { notation: "compact", maximumSignificantDigits: 2 }).format(value)}
          </span>
        </>
      ) : countLabel(value)}
    </span>
  ) : null;
}

function MarkButton({ type, active, toggle, size, count }) {
  const like = type === "liked";
  const label = like
    ? active
      ? "取消喜欢"
      : "喜欢这条帖子"
    : active
      ? "移除书签"
      : "加入书签";
  const [pulse, setPulse] = useState(0);
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      aria-pressed={active}
      className={
        "group/mark inline-flex h-9 min-w-9 shrink-0 items-center justify-center transition-colors duration-200 " +
        (like
          ? "hover:text-liked focus-visible:text-liked aria-pressed:text-liked"
          : "hover:text-accent focus-visible:text-accent aria-pressed:text-accent")
      }
      onClick={() => {
        if (!active) setPulse((n) => n + 1);
        toggle(type);
      }}
    >
      <span
        className={
          "relative grid size-[35px] shrink-0 place-items-center rounded-full transition-colors duration-200 " +
          (like
            ? "group-hover/mark:bg-liked/10 group-focus-visible/mark:bg-liked/10"
            : "group-hover/mark:bg-accent/10 group-focus-visible/mark:bg-accent/10")
        }
      >
        {active && pulse > 0 && like && (
          <span
            key={pulse}
            aria-hidden="true"
            className="mark-burst pointer-events-none absolute inset-0"
          />
        )}
        <Icon
          key={(active ? "on" : "off") + pulse}
          icon={like ? "lucide:heart" : "lucide:bookmark"}
          size={size}
          strokeWidth={active ? 2 : 1.8}
          fill={active ? "currentColor" : "none"}
          className={
            (active ? "[&_path]:fill-current " : "") +
            (active && pulse > 0 ? (like ? "mark-like" : "mark-save") : "")
          }
        />
      </span>
      {count > 0 && (
        <span className="-ml-1.5">
          <SnapshotCount value={count} label={like ? "喜欢" : "书签"} />
        </span>
      )}
    </button>
  );
}

function usePostActions({ post, detail, replyCount }) {
  const { current, toggle, error } = usePostMarks(post);
  const size = detail ? 22.5 : 18.75;
  const metrics = post.metrics || {};
  const feedViews = !detail && metrics.views != null;
  const share = (
    <Share
      post={current}
      toggle={toggle}
      size={size}
      error={error}
    />
  );
  const bookmark = (
    <MarkButton
      type="bookmarked"
      count={detail ? metrics.bookmarks : undefined}
      size={size}
      active={!!current.bookmarked}
      toggle={toggle}
    />
  );
  const href = postEventUrl(post);
  function renderActions(mode) {
    const stage = mode === "stage";
    const panel = mode === "panel";
    const size = panel || detail ? 22.5 : 18.75;
    function jump(event) {
      if (!detail || mode !== "feed" || event.metaKey || event.ctrlKey ||
          event.shiftKey || event.altKey) return;
      event.preventDefault();
      const hash = event.currentTarget.hash;
      // Keep this activity's history key. If the panel is still in flight,
      // PostDetail will honor the requested anchor as soon as it arrives.
      history.replaceState(history.state, "", hash);
      const target = document.getElementById(hash.slice(1));
      if (!target) return;
      if (hash === "#versions") target.open = true;
      target.scrollIntoView();
    }
    return (
      <>
        <Link
          className={actionIcon + " -ml-2 relative !w-auto min-w-9 pl-1"}
          aria-label="查看已归档回复"
          title="查看已归档回复"
          href={href + "#replies"}
          prefetch={false}
          onClick={jump}
        >
          <Icon icon="lucide:message-circle" size={size} />
          <SnapshotCount value={metrics.replies ?? replyCount} label="回复" />
        </Link>
        {metrics.reposts != null && (
          <span className="inline-flex h-9 items-center" title="抓取时的转帖数">
            <Icon icon="lucide:repeat-2" size={size} />
            <SnapshotCount value={metrics.reposts} label="转帖" />
          </span>
        )}
        {metrics.reposts == null && (
          <Link
            className={actionIcon}
            title="查看历史版本"
            aria-label="查看帖子历史"
            href={href + "#versions"}
            prefetch={false}
            onClick={jump}
          >
            <Icon icon="lucide:history" size={size} />
          </Link>
        )}
        <MarkButton
          type="liked"
          count={metrics.likes}
          size={size}
          active={!!current.liked}
          toggle={toggle}
        />
        {((mode === "feed" && feedViews) || (stage && metrics.views != null)) && (
          <span
            className={"inline-flex h-9 items-center" + (stage ? " max-[420px]:hidden" : "")}
            title="抓取时的浏览量"
          >
            <Icon icon="lucide:chart-no-axes-column" size={size} />
            <SnapshotCount value={metrics.views} label="浏览" />
          </span>
        )}
        {mode === "feed" ? (
          <>
            {bookmark}
            {share}
          </>
        ) : (
          <div className="flex items-center">
            {!stage && (
              <MarkButton
                type="bookmarked"
                count={detail || panel ? metrics.bookmarks : undefined}
                size={size}
                active={!!current.bookmarked}
                toggle={toggle}
              />
            )}
            <Share
              post={current}
              panel={panel}
              toggle={toggle}
              size={size}
              error={error}
            />
          </div>
        )}
      </>
    );
  }

  return { renderActions, error, bookmark, share, feedViews };
}

function ClipActions({ post, mode }) {
  const { renderActions } = usePostActions({ post });
  return renderActions(mode);
}

function PostCard({
  post,
  detail = false,
  quote,
  tile,
  inFeed,
  connected,
  linkedAbove,
  directReply,
  replyHandle,
  parent = post.parentAuthor,
  contextFor,
  preceding,
  replyCount,
}) {
  const router = useRouter();
  const { author, createdAt } = postByline(post);
  const cleanup = useInlineCleanup();
  const selected = cleanup?.has(post.id);
  if (cleanup?.isRemoved(post.replyTo)) parent = null;
  const href = postEventUrl(post);
  const metrics = post.metrics || {};
  function openDetail(card, hash = "") {
    rememberPostOrigin(card, href);
    return openPost(href, post, quote, hash, preceding);
  }
  const { renderActions, error, bookmark, share, feedViews } = usePostActions({
    post,
    detail,
    replyCount,
  });
  const avatar = author.id ? (
    <AuthorLink
      author={author}
      className="relative shrink-0 rounded-full transition-[filter] duration-200 hover:brightness-90"
      aria-label="查看作者主页"
    >
      <Avatar author={author} />
    </AuthorLink>
  ) : (
    <Avatar author={author} />
  );
  const byline = (
    <header
      className={"flex min-w-0 items-start gap-2 " + (detail ? "mb-3" : "")}
    >
      {detail && avatar}
      <div
        className={
          "flex min-w-0 flex-1 gap-x-1 text-[15px] leading-5 [&>*]:max-w-full " +
          (detail ? "flex-col items-start" : "flex-wrap items-baseline")
        }
      >
        {author.id ? (
          <AuthorLink
            author={author}
            className="min-w-0 truncate font-bold hover:underline"
          >
            <AuthorName author={author} />
          </AuthorLink>
        ) : (
          <AuthorCard author={author} />
        )}
        {/* Wrap metadata together when the name needs the whole line. */}
        <div className="flex min-w-0 items-baseline gap-1 text-secondary empty:hidden">
          {author.handle &&
            (author.id ? (
              <AuthorLink
                author={author}
                className={"min-w-0 truncate " + (detail ? "" : "max-[420px]:text-[13px]")}
              >
                @{author.handle}
              </AuthorLink>
            ) : (
              <span className="truncate">@{author.handle}</span>
            ))}
          {!detail && (!post.repostAuthor || createdAt) && (
            <>
              {author.handle && <span>·</span>}
              <Link
                className="shrink-0 hover:underline"
                href={href}
                prefetch={false}
                title={dateLabel(createdAt, true)}
              >
                <time dateTime={createdAt || undefined}>
                  {shortDate(createdAt)}
                </time>
              </Link>
            </>
          )}
        </div>
      </div>
      <PostCleanupButton post={post} />
      <PostMenu post={post} detail={detail} />
    </header>
  );
  const actions = renderActions("feed");
  const text = threadReplyText(post.text, replyHandle);
  const mentionOnly = post.text && !text && !post.media?.length &&
    !post.article && !post.poll && !post.quoteId;
  const body = (
    <>
      {byline}
      <PostSource post={post} detail={detail} />
      {post.replyTo && parent === null && !directReply && (
        <span className="block text-[15px] leading-5 text-secondary">
          上文未归档
        </span>
      )}
      {post.replyTo && parent !== null && (
        <Link
          className={
            "block truncate text-[15px] leading-5 text-link hover:underline " +
            (linkedAbove || directReply
              ? "sr-only focus-visible:not-sr-only"
              : "mb-1")
          }
          href={postUrl(post.replyTo)}
          prefetch={false}
        >
          {parent?.handle ? (
            <>
              <span className="text-secondary">{contextFor ? "回复给 " : "回复 "}</span>
              <AuthorName author={parent}>@{parent.handle}</AuthorName>
            </>
          ) : (
            "回复的帖子"
          )}
        </Link>
      )}
      {mentionOnly && (
        <span className="text-[15px] leading-5 text-secondary">回复了此帖</span>
      )}
      {text && (
        <div className="pt-0.5">
          <PostText
            text={text}
            detail={detail}
            itemId={post.eventId || post.id}
          />
        </div>
      )}
      <PostPoll poll={post.poll} postId={post.id} />
      {post.article &&
        (detail ? (
          <section className="mt-4 border-t border-line pt-3">
            <h2 className="text-xl font-bold">文章正文</h2>
            <p
              className="mt-2 text-[17px] leading-7 whitespace-pre-wrap wrap-anywhere"
              dir="auto"
            >
              {post.article}
            </p>
          </section>
        ) : (
          <Link className={related + " font-bold"} href={href} prefetch={false}>
            阅读文章
            <Icon icon="lucide:arrow-up-right" size={15} />
          </Link>
        ))}
      <MediaGrid
        items={post.media}
        post={post}
        actions={renderActions("stage")}
        sideActions={renderActions("panel")}
        inFeed={inFeed}
        canBlock={Boolean(author.id)}
        inset={detail ? "detail" : "feed"}
      />
      {post.quoteId && (
        <Quote
          id={post.quoteId}
          known={post.quote === undefined ? quote : post.quote}
        />
      )}
      {detail && (!post.repostAuthor || createdAt) && (
        <Link
          className="mt-4 block w-fit text-[15px] leading-5 text-secondary hover:underline"
          href={href}
          prefetch={false}
        >
          <time dateTime={createdAt || undefined}>
            {dateLabel(createdAt, true)}
          </time>
          {metrics.views != null && (
            <span title="抓取时的浏览量">
              {" "}
              · <b className="text-content">{countLabel(metrics.views)}</b>{" "}
              次查看
            </span>
          )}
        </Link>
      )}
      <footer
        data-views={feedViews || undefined}
        className={
          "post-actions @container/metrics relative grid items-center text-secondary " +
          (detail
            ? "-mx-2 mt-4 min-h-14 border-t border-line"
            : "-mx-3 mt-1 min-h-11 data-[views=true]:max-[360px]:-mx-4")
        }
      >
        {actions}
      </footer>
      {error && <ErrorBox text={error} />}
    </>
  );
  return (
    <article
      id={detail ? "focused-post" : undefined}
      data-post-id={post.id}
      data-selected={!!selected}
      data-reading-item={contextFor ? "parent-of-" + contextFor : "post-" + (post.eventId || post.id)}
      className={
        tile
          ? "group/tile relative aspect-square min-w-0 bg-surface"
          : "relative min-w-0 bg-canvas px-4 pt-3 data-selecting:select-none data-selecting:[-webkit-touch-callout:none] data-[selected=true]:bg-accent/[.07] data-[selected=true]:shadow-[inset_3px_0_var(--color-accent)] " +
            (detail
              ? "scroll-mt-[53px] border-b border-line"
              : "cursor-pointer pb-1 transition-colors duration-200 hover:bg-hover")
      }
      onClickCapture={(e) => {
        if (detail || cleanup?.active || e.defaultPrevented || e.button !== 0 ||
            e.metaKey || e.ctrlKey || e.shiftKey || e.altKey ||
            !e.currentTarget.contains(e.target) || e.target.closest("dialog")) return;
        const link = e.target.closest("a");
        const url = link?.getAttribute("href");
        if ((url === href || url === href + "#replies" || url === href + "#versions") &&
            !link.target && openDetail(e.currentTarget, link.hash))
          e.preventDefault();
      }}
      onClick={(e) => {
        const selection = window.getSelection();
        if (
          e.defaultPrevented ||
          !e.currentTarget.contains(e.target) ||
          e.target.closest(
            "a,button,input,dialog,video,label,summary,select,textarea,[role=button]",
          ) ||
          (selection?.type === "Range" &&
            selection.containsNode(e.currentTarget, true) &&
            selection.toString())
        )
          return;
        if (!cleanup?.active && !detail && !openDetail(e.currentTarget)) router.push(href);
      }}
      {...selectionEvents(cleanup, post)}
    >
      {linkedAbove && parent && (
        <Link
          href={postUrl(post.replyTo)}
          prefetch={false}
          tabIndex={-1}
          aria-hidden="true"
          className="absolute top-0 left-[35px] h-2 w-0.5 bg-outline before:absolute before:-inset-x-3 before:inset-y-0 hover:bg-secondary"
        />
      )}
      {tile ? (
        <>
          <MediaGrid
            items={post.media}
            post={post}
            actions={renderActions("stage")}
            sideActions={renderActions("panel")}
            inFeed={inFeed}
            canBlock={Boolean(author.id)}
            tile
          />
          <PostSource post={post} tile />
          {!cleanup?.active && (
            <div className="absolute inset-x-0 bottom-0 flex h-9 items-center justify-between bg-gradient-to-t from-black/75 to-transparent px-1 text-white transition-opacity group-focus-within/tile:opacity-100 group-hover/tile:opacity-100 pointer-fine:opacity-0">
              <Link
                className={actionIcon}
                aria-label="打开帖子"
                title={post.text}
                href={href}
                prefetch={false}
              >
                <Icon icon="lucide:arrow-up-right" size={18} />
              </Link>
              {bookmark}
              <div className="mr-2 flex">{share}</div>
            </div>
          )}
          {error && <ErrorBox text={error} />}
        </>
      ) : (
        <>
          {post.pinned && (
            <div
              className="mb-1 flex items-center gap-3 pl-6 text-[13px] leading-4 font-bold text-secondary"
              title="上次采集时，作者在原站置顶了这条帖子"
            >
              <Icon icon="archive:pin" size={16} />
              置顶
            </div>
          )}
          <RepostHeader post={post} />
          {detail ? (
            body
          ) : (
            <div className="grid grid-cols-[40px_minmax(0,1fr)] gap-2">
              <div className="relative flex flex-col items-center">
                {/* Put the gutter's hit target behind the avatar. Touch
                    browsers otherwise snap nearby taps to the author link. */}
                {!cleanup?.active && (
                  <Link
                    href={href}
                    prefetch={false}
                    tabIndex={-1}
                    aria-label="查看帖子详情"
                    className="absolute -top-1 -bottom-1 -left-4 w-16"
                  />
                )}
                {avatar}
                {connected && (
                  <div className="mt-1 -mb-1 w-0.5 grow bg-outline" />
                )}
              </div>
              <div data-post-body="" className="min-w-0">{body}</div>
            </div>
          )}
        </>
      )}
    </article>
  );
}
// Wait for a deliberate scroll. Short feeds and restored history keep a manual
// pager, so a stalled or empty cursor cannot trigger a loop of requests.
function MorePosts({ load, busy, error }) {
  const end = useRef(null);
  const waitingForInput = useRef(true);
  useEffect(() => {
    if (busy || error) return;
    let timer;
    const nearEnd = () => {
      if (waitingForInput.current) return;
      if (end.current?.getBoundingClientRect().top > window.innerHeight + 300) {
        clearTimeout(timer);
        timer = null;
      } else if (window.scrollY > 0 && !timer) {
        timer = setTimeout(load, 130);
      }
    };
    const intent = (event) => {
      if (
        event.type === "keydown" &&
        !["ArrowUp", "PageUp", "ArrowDown", "PageDown", "End", " "].includes(
          event.key,
        )
      )
        return;
      waitingForInput.current = false;
      // At the physical end a downward wheel event need not scroll at all.
      if (event.type === "wheel" && event.deltaY > 0) nearEnd();
    };
    const controller = new AbortController();
    if (waitingForInput.current)
      for (const type of ["wheel", "touchmove", "keydown", "pointerdown"])
        window.addEventListener(type, intent, {
          passive: true,
          signal: controller.signal,
        });
    window.addEventListener("scroll", nearEnd, { passive: true });
    return () => {
      controller.abort();
      window.removeEventListener("scroll", nearEnd);
      clearTimeout(timer);
    };
  }, [load, busy, error]);
  return (
    <div ref={end} className="mx-auto mt-5 text-center">
      <button className={button} disabled={busy} onClick={load}>
        <Icon
          icon={busy ? "lucide:loader-circle" : "lucide:chevron-down"}
          className={busy ? "animate-spin" : ""}
          size={16}
        />
        {busy ? "读取中…" : "加载更多"}
      </button>
      {error && <ErrorBox text={error} />}
    </div>
  );
}

const FeedCard = memo(PostCard);

function FeedResults({
  grid,
  updateCount,
  endpoint,
  section,
  filters,
  path,
  retry,
  first,
}) {
  const [extra, setExtra] = useState(() => readFeed(endpoint, first.view));
  const cleanup = useInlineCleanup();
  const [busy, setBusy] = useState(false);
  const [moreError, setMoreError] = useState("");
  const marks = useConfirmedMarks((values) => {
    if (
      (section === "likes" && values.liked === false) ||
      (section === "bookmarks" && values.bookmarked === false)
    )
      updateCount();
  });
  useLayoutEffect(() => {
    saveFeed(
      endpoint,
      cleanup?.deleted.size ? prunePages(extra, cleanup.deleted) : extra,
      marks,
      first.view,
    );
  }, [endpoint, extra, marks, cleanup?.deleted, first.view]);
  const removed = cleanup?.deleted;
  const { posts, byId } = useMemo(() => {
    const combined = new Map(
      [...(first.data?.posts || []), ...(extra?.posts || [])].map((p) => [
        p.eventId || p.id,
        marks[p.id] ? { ...p, ...marks[p.id] } : p,
      ]),
    );
    const posts = [...combined.values()].filter(
      (p) =>
        !removed?.has(p.id) &&
        (section === "likes"
          ? p.liked
          : section === "bookmarks"
            ? p.bookmarked
            : true),
    );
    return { posts, byId: new Map(posts.map((post) => [post.id, post])) };
  }, [first.data?.posts, extra, marks, removed, section]);
  const cursor = extra ? extra.nextCursor : first.data?.nextCursor;
  const pending = useRef(null);
  useEffect(() => () => pending.current?.abort(), []);
  const loadMore = useCallback(async () => {
    if (!cursor || busy || pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setMoreError("");
    try {
      const url = new URL(endpoint, location.origin);
      url.searchParams.delete("limit");
      url.searchParams.set("cursor", cursor);
      url.searchParams.set("includeTotal", "0");
      const response = await api(url.pathname + url.search, { signal: controller.signal });
      if (controller.signal.aborted) return;
      setExtra((previous) => ({
        posts: [...(previous?.posts || []), ...response.posts],
        nextCursor: response.nextCursor,
        ...(response.parents && { parents: { ...previous?.parents, ...response.parents } }),
      }));
    } catch (e) {
      if (!controller.signal.aborted) setMoreError(e.message);
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }, [endpoint, cursor, busy]);
  const videoFeed = useMemo(
    () => ({
      posts, hasMore: !!cursor, loadMore, busy, moreError,
      actionsFor: (other, mode) => (
        <ClipActions key={other.id} post={other} mode={mode} />
      ),
    }),
    [posts, cursor, loadMore, busy, moreError],
  );
  if (first.error) return <ErrorBox text={first.error} retry={retry} />;
  if (!first.data) return <Loading />;
  const filtered = hasFilters(section, filters);
  const [title, info] = filtered
    ? ["没有匹配的帖子", "试试其他关键词，或放宽日期和内容类型。"]
    : filters.following === "1"
      ? ["这里还没有帖子", "在归档作者中关注账号，已备份的帖子就会出现在这里。"]
      : emptyLabels[section] || [
          "归档里还没有帖子",
          "添加账号、保存帖子链接，或导入已有的 JSON 归档。",
        ];
  return (
    <>
      {!posts.length && !cursor && (
        <Empty
          title={title}
          info={info}
          clear={filtered ? (section ? path : "/?kind=all") : null}
          manage={
            !filtered &&
            filters.following !== "1" &&
            (section === "" || section === "media")
          }
        />
      )}
      {!posts.length && !filtered && filters.following === "1" && (
        <Link
          className="mx-auto block w-fit font-bold text-link hover:underline"
          href="/authors"
        >
          查看归档作者
        </Link>
      )}
      {!posts.length &&
        filters.following !== "1" &&
        !section &&
        filters.kind === "original" &&
        !filtered && (
          <Link
            href="/?kind=all"
            className="mx-auto mb-6 block w-fit text-link hover:underline"
          >
            查看全部内容，包括回复和转帖
          </Link>
        )}
      <div
        data-feed-rows=""
        className={
          grid
            ? "grid grid-cols-3 gap-1 p-1"
            : "divide-y divide-line border-b border-line bg-canvas empty:hidden"
        }
      >
        <TimelineMedia.Provider value={videoFeed}>
          {posts.map((p) => {
            const key = p.eventId || p.id;
            const parent = !grid && p.replyTo && p.replyTo !== p.id && !removed?.has(p.replyTo) &&
              (extra?.parents?.[p.replyTo] ?? first.data?.parents?.[p.replyTo]);
            if (!parent || parent.id !== p.replyTo) return (
              <FeedCard key={key} tile={grid} inFeed quote={byId.get(p.quoteId)} post={p} />
            );
            const above = marks[parent.id] ? { ...parent, ...marks[parent.id] } : parent;
            const author = above.unavailable ? null : postAuthor(above);
            return (
              <div key={key} data-reply-pair="">
                {above.unavailable ? (
                  <UnavailableReply reason={above.unavailable} above />
                ) : (
                  <FeedCard post={above} contextFor={key} connected
                    replyHandle={above.parentAuthor?.handle} quote={above.quote} />
                )}
                <FeedCard inFeed post={p} preceding={above} parent={author}
                  replyHandle={author?.handle} quote={byId.get(p.quoteId)} linkedAbove directReply />
              </div>
            );
          })}
        </TimelineMedia.Provider>
      </div>
      {cursor && (
        <MorePosts key={cursor} load={loadMore} busy={busy} error={moreError} />
      )}
    </>
  );
}

const isGridMode = (value) => typeof value === "boolean";

export function useFeedResource({ section, id, filters, revision }) {
  const path = section === "authors" ? authorUrl(id) : "/" + section;
  const endpoint = queryPath("/feed", {
    ...filters,
    owner: section === "authors" ? id : undefined,
    includeParents: section === "authors" && filters.kind === "reply" ? "1" : undefined,
    home: !section ? "1" : undefined,
    author: filters.author?.replace(/^@(?![0-9]+$)/, ""),
    kind:
      section === "media"
        ? "media"
        : filters.kind === "all"
          ? undefined
          : filters.kind,
    collection: { likes: "liked", bookmarks: "bookmarked" }[section],
    // Keep the first paint small. Once there is real scroll intent, fetch
    // deeper pages in the server's full batches without recounting.
    limit: section === "authors"
      ? (filters.kind === "article" ? 6 : filters.kind === "media" ? 24 : 12)
      : !section ? 16 : undefined,
    includeTotal: !section ? "0" : undefined,
  });
  const cleanup = useInlineCleanup();
  const currentRevision = revision + (cleanup?.deleted.size ?? 0);
  const enabled = section !== "authors" || Boolean(id);
  const first = useReadingResource(
    enabled ? endpoint : null, currentRevision, true, !section && hasFilters(section, filters),
  );
  return { path, endpoint, first, currentRevision };
}

export function Feed(props) {
  const resource = useFeedResource(props);
  return <FeedView {...props} {...resource} />;
}

export function FeedView({ section, id, filters, retry, path, endpoint, first, currentRevision }) {
  const [count, setCount] = useState(null);
  const media =
    section === "media" || (section === "authors" && filters.kind === "media");
  const [grid, setGrid] = useViewState(
    "media-grid",
    true,
    media ? isGridMode : undefined,
  );
  async function updateCount() {
    try {
      const data = await api(
        endpoint + (endpoint.includes("?") ? "&" : "?") + "countOnly=1",
      );
      setCount({
        endpoint,
        revision: currentRevision,
        total: data.total ?? (!data.nextCursor ? data.posts.length : null),
      });
    } catch {
      /* Keep the last confirmed count while offline. */
    }
  }
  const results = first.view ? (
    <FeedResults
      grid={media && grid}
      updateCount={updateCount}
      first={first}
      key={first.view.key + ":" + first.generation}
      endpoint={endpoint}
      section={section}
      filters={filters}
      path={path}
      retry={retry}
    />
  ) : <Loading />;
  return (
    <>
      <Filters
        grid={grid}
        setGrid={media ? setGrid : undefined}
        section={section}
        id={id}
        filters={filters}
        key={JSON.stringify(filters)}
        total={
          (count?.endpoint === endpoint && count.revision === currentRevision
            ? count.total
            : null) ??
          first.data?.total ??
          (first.counting ? "统计中…" : null) ??
          (first.data && !first.data.nextCursor
            ? first.data.posts.length
            : null)
        }
        loading={!first.data && !first.error}
      />
      <ReadingUpdates resource={first} home={!section} profile={section === "authors"} />
      {section === "authors" ? <div data-profile-feed="">{results}</div> : results}
    </>
  );
}

function ReplyCards({ rows, root, marks }) {
  const id = root.id;
  const thread = new Map(rows.filter((p) => !p.unavailable).map((p) => [p.id, p]));
  thread.set(id, root);
  return rows.map((p, index) => {
    if (p.unavailable)
      return (
        <UnavailableReply
          key={"stub:" + p.id}
          reason={p.unavailable}
        />
      );
    const followingParent =
      !!p.replyTo && rows[index - 1]?.id === p.replyTo;
    const next = rows[index + 1];
    const inThread = postAuthor(thread.get(p.replyTo));
    return (
      <div
        key={p.eventId || p.id}
        className={
          followingParent
            ? ""
            : "border-line not-first-of-type:border-t"
        }
      >
        <FeedCard
          post={marks[p.id] ? { ...p, ...marks[p.id] } : p}
          connected={
            next?.replyTo === p.id &&
            !next.unavailable &&
            next.parentAuthor !== null
          }
          linkedAbove={followingParent}
          replyHandle={inThread?.handle ?? p.parentAuthor?.handle}
          directReply={p.replyTo === id}
          parent={p.parentAuthor === undefined ? inThread : p.parentAuthor}
          quote={p.quote !== undefined ? p.quote : thread.get(p.quoteId)}
        />
      </div>
    );
  });
}

export function PostDetail({ id, eventId, revision, retry }) {
  const { admin } = useSession();
  const cleanup = useInlineCleanup();
  const resource = useReadingResource(postUrl(id, eventId), revision);
  const { data: original, preview: card, error, restored } = resource;
  const snapshot = original ?? card;
  const data =
    snapshot && !cleanup?.isRemoved(id)
      ? {
          ...snapshot,
          replies: original?.replies.filter((p) => !cleanup?.isRemoved(p.id)) ?? [],
        }
      : null;
  useEffect(() => {
    if (!original || restored) return;
    const anchor = window.location.hash.slice(1);
    if (anchor !== "versions" && anchor !== "replies") return;
    const el = document.getElementById(anchor);
    if (!el) return;
    if (anchor === "versions") el.open = true;
    el.scrollIntoView();
  }, [original, restored]);
  const marks = useConfirmedMarks();
  const parentId = data?.post.replyTo;
  const fallback = useReadingResource(
    original && parentId && !data.parentUnavailable && data.parent === undefined ? postUrl(parentId) : null,
    revision,
  );
  const parent = cleanup?.isRemoved(parentId)
    ? null
    : (data?.parent ?? fallback.data?.post);
  const notice = !parent && !cleanup?.isRemoved(parentId) && data?.parentUnavailable;
  const positioned = useRef(false);
  useLayoutEffect(() => {
    if (snapshot && !restored) return revealPost(!!parentId);
  }, [!!snapshot, restored, parentId]);
  useLayoutEffect(() => {
    if (!parent || restored || positioned.current || window.location.hash) return;
    positioned.current = true;
    document
      .getElementById("focused-post")
      ?.scrollIntoView({ block: "start", behavior: "instant" });
  }, [parent, restored]);
  const [confirm, setConfirm] = useState(false);
  const [historyOpen, setHistoryOpen] = useViewState("versions-open", false);
  const [busy, setBusy] = useState(false);
  const [removeError, setRemoveError] = useState("");
  const preview = useResource(
    confirm ? postUrl(id) + "/deletion-preview" : null,
  );
  const router = useRouter();
  async function remove() {
    setBusy(true);
    setRemoveError("");
    try {
      await mutate(postUrl(id), "DELETE");
      forgetPosts([id]);
      router.replace("/");
    } catch (e) {
      setRemoveError(e.message);
      setBusy(false);
    }
  }
  return (
    <>
      {error && !data ? (
        <ErrorBox text={error} retry={retry} />
      ) : !data ? (
        <Loading />
      ) : (
        <>
          <ReadingUpdates resource={resource} />
          {notice && <UnavailableReply reason={notice} above />}
          {parent && (
            <PostCard
              post={{ ...parent, ...marks[parent.id] }}
              connected
            />
          )}
          <div className={parent ? "min-h-[calc(100dvh-53px)]" : undefined}>
            <PostCard
              detail
              post={{ ...data.post, ...marks[id] }}
              linkedAbove={!!parent}
              directReply={!!notice}
              parent={
                postAuthor(parent) ??
                (data.parent === null || fallback.error ? null : undefined)
              }
              quote={data.quote}
              replyCount={original && (data.replyTotal ?? data.replies.length)}
            />
            <section id="replies" aria-busy={!original && !error} className="scroll-mt-16 border-b border-line">
              <h2 className="sr-only">已归档的回复</h2>
              {error ? (
                <ErrorBox text={error} retry={retry} />
              ) : !original ? (
                <div role="status" aria-label="正在加载回复" className="flex gap-3 p-4 motion-safe:animate-pulse">
                  <div className="size-10 rounded-full bg-surface" />
                  <div className="flex-1 space-y-2 pt-1">
                    <div className="h-3 w-1/3 rounded-full bg-surface" />
                    <div className="h-3 w-4/5 rounded-full bg-surface" />
                  </div>
                </div>
              ) : (
                <ReplyPages
                  path={resource.path}
                  head={data}
                  resource={resource}
                  revoked={resource.revoke}
                  reload={retry}
                  empty={<p className={muted + " px-4 py-5"}>尚未归档回复。</p>}
                >
                  {(rows) => <ReplyCards rows={rows} root={data.post} marks={marks} />}
                </ReplyPages>
              )}
            </section>
            {original && <details
              id="versions"
              open={historyOpen}
              onToggle={(event) => setHistoryOpen(event.currentTarget.open)}
              className="group/history scroll-mt-16 border-b border-line"
            >
              <summary className="flex list-none items-center gap-3 px-4 py-3 font-bold transition-colors hover:bg-hover">
                <Icon icon="lucide:history" size={18} />
                历史版本{" "}
                <span className="font-normal text-secondary">
                  {data.versions.length}
                </span>
                <Icon
                  icon="lucide:chevron-down"
                  size={18}
                  className="ml-auto text-secondary motion-safe:transition-transform group-open/history:rotate-180"
                />
              </summary>
              {!historyOpen ? null : data.versions.length ? (
                data.versions.map((v, i) => (
                  <div
                    key={v.id ?? v.observedAt + ":" + i}
                    className="border-t border-line px-4 py-3"
                  >
                    <div className="mb-2 flex items-center gap-2 text-[13px] text-secondary">
                      <time dateTime={v.observedAt}>
                        {dateLabel(v.observedAt, true)}
                      </time>
                      {v.selected && <b className="text-link">当前版本</b>}
                    </div>
                    {v.text && (
                      <p
                        className="whitespace-pre-wrap wrap-anywhere"
                        dir="auto"
                      >
                        {v.text}
                      </p>
                    )}
                    {v.article && (
                      <p
                        className="mt-2 leading-6 whitespace-pre-wrap wrap-anywhere"
                        dir="auto"
                      >
                        {v.article}
                      </p>
                    )}
                    <PostPoll poll={v.poll} />
                    <MediaGrid
                      items={v.media}
                      canBlock={!data.post.repostAuthor && !!data.post.author.id}
                    />
                  </div>
                ))
              ) : (
                <p className={muted + " px-4 pb-4"}>尚无历史版本。</p>
              )}
            </details>}
            {original && admin && <div className="mx-4 my-6">
              {confirm ? (
                <div className="rounded-lg border border-danger/35 bg-canvas p-3.5 [&>p]:mb-2 [&>button+button]:ml-2">
                  <p>确定从本地归档删除这条帖子？</p>
                  {preview.data?.sharedObjects !== undefined && (
                    <p className={muted}>
                      保留 {preview.data.sharedObjects} 份共享文件，预计回收{" "}
                      {preview.data.reclaimableObjects} 份文件（
                      {preview.data.reclaimableBytes.toLocaleString()} 字节）。
                    </p>
                  )}
                  {preview.error && <ErrorBox text={preview.error} />}
                  <button
                    className={button}
                    disabled={busy}
                    onClick={() => setConfirm(false)}
                  >
                    取消
                  </button>
                  <button
                    className={button + " text-danger!"}
                    disabled={busy}
                    onClick={remove}
                  >
                    确认删除
                  </button>
                </div>
              ) : (
                <button
                  className={textButton + " text-danger!"}
                  onClick={() => setConfirm(true)}
                >
                  <Icon icon="lucide:trash-2" size={14} />
                  从归档删除
                </button>
              )}
              {removeError && <ErrorBox text={removeError} />}
            </div>}
          </div>
        </>
      )}
    </>
  );
}
