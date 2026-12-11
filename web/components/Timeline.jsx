"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import Icon from "./Icon";
import Share from "./Share";
import { AuthorCard, PostMenu } from "./PostMenus";
import { rememberFeed, returnPosition } from "./reading-position";
import {
  button,
  field,
  iconButton,
  muted,
  panel,
  smallHeading,
  textButton,
} from "./styles";
import { api, dateLabel, mutate, queryPath, useResource } from "./client";
import { Avatar, Empty, ErrorBox, Loading, MediaGrid } from "./Shared";

const related =
  "inline-flex items-center gap-1.5 py-1 text-[13px] text-link hover:underline";
const postUrl = (id) => "/posts/" + encodeURIComponent(id);
const authorUrl = (id) => "/authors/" + encodeURIComponent(id);
const emptyLabels = {
  bookmarks: ["还没有书签", "点击帖子下方的书签图标，保存稍后想读的内容。"],
  likes: ["还没有喜欢的帖子", "点击帖子下方的爱心，可以在这里再次找到它。"],
  media: ["还没有归档媒体", "导入包含图片或视频的帖子后，可在这里浏览。"],
  authors: ["还没有这位作者的帖子", "已归档的作者内容会显示在这里。"],
};

function Filters({ section, id, filters, total, loading }) {
  const router = useRouter(),
    form = useRef(null);
  const [open, setOpen] = useState(false),
    [q, setQ] = useState(filters.q || "");
  const path = section === "authors" ? authorUrl(id) : "/" + section;
  const update = (values) =>
    router.push(
      queryPath(path, {
        ...filters,
        ...values,
        ...(section === "" ? { collection: "all" } : {}),
      }),
    );
  const options = [
    ["", "全部内容"],
    ["original", "原创"],
    ["reply", "回复"],
    ["repost", "转帖"],
    ["article", "文章"],
  ];
  return (
    <>
      <div className="px-4 pt-3 pb-1">
        <form
          role="search"
          onSubmit={(e) => {
            e.preventDefault();
            update({ q: q.trim() });
          }}
          className="flex min-h-11 items-center gap-2.5 rounded-full border border-transparent bg-surface px-4 text-secondary focus-within:border-accent focus-within:bg-canvas focus-within:ring-1 focus-within:ring-accent"
        >
          <button aria-label="提交搜索" type="submit">
            <Icon icon="lucide:search" size={18} />
          </button>
          <input
            className="min-w-0 flex-1 bg-transparent py-2.5 text-sm leading-[22px] text-content outline-none! placeholder:text-secondary"
            type="search"
            aria-label="搜索归档"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="搜索我的归档"
          />
          {q && (
            <button
              type="button"
              aria-label="清除搜索"
              onClick={() => {
                setQ("");
                update({ q: "" });
              }}
            >
              <Icon icon="lucide:circle-x" size={17} />
            </button>
          )}
          <button
            type="button"
            aria-label="筛选条件"
            aria-expanded={open}
            onClick={() => setOpen(!open)}
          >
            <Icon icon="lucide:sliders-horizontal" size={16} />
          </button>
        </form>
        {open && (
          <form
            ref={form}
            className="mt-2 grid grid-cols-2 gap-2 rounded-xl border border-outline bg-canvas p-3 text-[13px] text-secondary"
            onSubmit={(e) => {
              e.preventDefault();
              const values = Object.fromEntries(new FormData(e.currentTarget));
              if (values.since && values.until && values.since > values.until) {
                e.currentTarget.elements.until.setCustomValidity(
                  "结束日期不能早于起始日期",
                );
                e.currentTarget.elements.until.reportValidity();
                return;
              }
              if (section === "")
                document.cookie =
                  "archive_timeline_kind=" +
                  (values.kind || "all") +
                  "; Path=/; Max-Age=31536000; SameSite=Strict";
              update(values);
            }}
            onChange={() => form.current?.elements.until.setCustomValidity("")}
          >
            {section !== "authors" && (
              <label>
                作者
                <input
                  name="author"
                  className={field}
                  defaultValue={filters.author}
                  placeholder="@用户名"
                />
              </label>
            )}
            {section !== "media" && (
              <label>
                内容类型
                <select
                  name="kind"
                  className={field}
                  defaultValue={filters.kind || ""}
                >
                  {options.map(([v, name]) => (
                    <option key={v} value={v}>
                      {name}
                    </option>
                  ))}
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
            <button className={button} type="submit">
              应用筛选
            </button>
            <button
              className={textButton}
              type="button"
              onClick={() => {
                if (section === "")
                  document.cookie =
                    "archive_timeline_kind=all; Path=/; Max-Age=31536000; SameSite=Strict";
                router.push(queryPath(path, { collection: "all" }));
              }}
            >
              清除筛选
            </button>
          </form>
        )}
      </div>
      <div className="flex min-h-11 max-[640px]:min-h-[49px] items-center justify-between gap-2 border-b border-line pr-2 pb-1 pl-4">
        <span role="status" className="text-[13px] leading-4 text-secondary">
          {loading
            ? "读取中…"
            : total === null
              ? ""
              : typeof total === "number"
                ? total.toLocaleString() + " 条结果"
                : total}
        </span>
        <label className="relative inline-flex min-h-10 items-center rounded-full px-3 hover:bg-surface">
          <select
            aria-label="排列顺序"
            className="cursor-pointer appearance-none bg-canvas/0 py-2 pr-6 text-sm font-bold text-content"
            value={filters.sort === "oldest" ? "oldest" : "latest"}
            onChange={(e) => update({ sort: e.target.value })}
          >
            <option value="latest">最新在前</option>
            <option value="oldest">最早在前</option>
          </select>
          <Icon
            className="pointer-events-none absolute right-3"
            icon="lucide:chevron-down"
            size={16}
          />
        </label>
      </div>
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

function PostCard({ post, detail = false, onMarks, remember }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const toggle = async (key) => {
    if (busy) return;
    setBusy(true);
    setError("");
    const values = { [key]: !post[key] };
    try {
      await mutate(postUrl(post.id) + "/marks", "PUT", values);
      onMarks(post.id, values);
      return true;
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };
  const router = useRouter();
  const author = post.author;
  return (
    <article
      className={
        "relative min-w-0 bg-canvas px-4 py-3 max-[640px]:px-[9px] " +
        (detail ? "border-b border-line" : "cursor-pointer hover:bg-hover")
      }
      onClickCapture={(e) => {
        if (
          !remember ||
          e.button !== 0 ||
          e.ctrlKey ||
          e.metaKey ||
          e.shiftKey ||
          e.altKey
        )
          return;
        const href = e.target.closest("a[href]")?.getAttribute("href");
        if (href?.startsWith("/posts/"))
          remember(decodeURIComponent(href.slice(7).split("#")[0]));
      }}
      onClick={(e) => {
        if (
          detail ||
          e.target.closest("a,button,input,dialog,video,label,summary") ||
          window.getSelection()?.toString()
        )
          return;
        remember?.(post.id);
        router.push(postUrl(post.id));
      }}
    >
      {post.kind === "repost" && (
        <div className="mb-3 flex items-center gap-1.5 text-xs text-secondary [&_time]:ml-auto">
          <Icon icon="lucide:repeat-2" size={14} />
          {post.owner?.id ? (
            <Link href={authorUrl(post.owner.id)}>{post.owner.name} 转帖</Link>
          ) : (
            "转帖"
          )}
          {post.eventAt && (
            <time dateTime={post.eventAt}>{dateLabel(post.eventAt)}</time>
          )}
        </div>
      )}
      <div className="grid grid-cols-[40px_minmax(0,1fr)] max-[640px]:grid-cols-[48px_minmax(0,1fr)] max-[640px]:[&>a>span]:size-12 max-[640px]:[&>span]:size-12 items-start gap-2">
        {author.id ? (
          <Link href={authorUrl(author.id)} aria-label="查看作者主页">
            <Avatar author={author} />
          </Link>
        ) : (
          <Avatar author={author} />
        )}
        <div className="min-w-0 max-[640px]:-mt-[3.5px]">
          <header className="flex items-start justify-between gap-1 max-[640px]:mb-[1.5px]">
            <div className="flex min-w-0 items-baseline gap-1 text-[15px] leading-5">
              <AuthorCard author={author} />
              {author.handle && (
                <span className="min-w-0 truncate text-secondary">
                  @{author.handle}
                </span>
              )}
              <span className="text-secondary">·</span>
              <Link
                className="shrink-0 text-secondary hover:underline"
                href={postUrl(post.id)}
                title={dateLabel(post.createdAt, true)}
              >
                <time dateTime={post.createdAt || undefined}>
                  {shortDate(post.createdAt)}
                </time>
              </Link>
            </div>
            <PostMenu id={post.id} detail={detail} />
          </header>
          {post.replyTo && (
            <Link className={related} href={postUrl(post.replyTo)}>
              <Icon icon="lucide:message-square" size={14} />
              回复的帖子
            </Link>
          )}
          {post.text &&
            (detail ? (
              <p className="my-1 text-lg leading-relaxed whitespace-pre-wrap wrap-anywhere">
                {post.text}
              </p>
            ) : (
              <Link
                href={postUrl(post.id)}
                className="block leading-5 max-[640px]:text-[15.5px] max-[640px]:leading-[20.67px] whitespace-pre-wrap wrap-anywhere hover:text-content"
              >
                {post.text}
              </Link>
            ))}
          {post.article &&
            (detail ? (
              <section className="mt-4 border-t border-line pt-3 [&_h2]:text-base [&_h2]:font-semibold [&_p]:mt-2 [&_p]:leading-loose [&_p]:whitespace-pre-wrap [&_p]:wrap-anywhere">
                <h2>文章正文</h2>
                <p>{post.article}</p>
              </section>
            ) : (
              <Link
                className={related + " font-semibold"}
                href={postUrl(post.id)}
              >
                阅读文章 <Icon icon="lucide:arrow-up-right" size={14} />
              </Link>
            ))}
          {post.quoteId && (
            <Link className={related} href={postUrl(post.quoteId)}>
              查看引用的帖子 <Icon icon="lucide:arrow-up-right" size={14} />
            </Link>
          )}
          <MediaGrid items={post.media} canBlock={Boolean(author.id)} />
          <footer className="mt-2 flex items-center justify-between text-secondary">
            <Link
              className={iconButton + " -ml-2 size-8"}
              aria-label="查看已归档回复"
              href={postUrl(post.id) + "#replies"}
            >
              <Icon icon="lucide:message-circle" size={17} />
            </Link>
            <button
              className={
                iconButton +
                " size-8 aria-pressed:text-liked aria-pressed:[&_svg]:fill-current"
              }
              type="button"
              aria-label={post.liked ? "取消喜欢" : "喜欢这条帖子"}
              aria-pressed={Boolean(post.liked)}
              disabled={busy}
              onClick={() => toggle("liked")}
            >
              <Icon icon="lucide:heart" size={17} />
            </button>
            <button
              className={
                iconButton +
                " size-8 aria-pressed:text-accent aria-pressed:[&_svg]:fill-current"
              }
              type="button"
              aria-label={post.bookmarked ? "移除书签" : "加入书签"}
              aria-pressed={Boolean(post.bookmarked)}
              disabled={busy}
              onClick={() => toggle("bookmarked")}
            >
              <Icon icon="lucide:bookmark" size={17} />
            </button>
            <Share post={post} busy={busy} toggle={toggle} />
          </footer>
          {error && <ErrorBox text={error} />}
        </div>
      </div>
    </article>
  );
}

function FeedResults({
  updateCount,
  endpoint,
  section,
  filters,
  path,
  revision,
  retry,
  first,
}) {
  const restoring = useRef(returnPosition(endpoint));
  const [extra, setExtra] = useState(() => restoring.current?.extra || null);
  useLayoutEffect(() => {
    if (!first.data || !restoring.current) return;
    const { y } = restoring.current;
    const frame = requestAnimationFrame(() => {
      window.scrollTo(0, y);
      restoring.current = null;
    });
    return () => cancelAnimationFrame(frame);
  }, [first.data]);
  const [busy, setBusy] = useState(false);
  const [moreError, setMoreError] = useState("");
  const [marks, setMarks] = useState({});
  if (first.error) return <ErrorBox text={first.error} retry={retry} />;
  if (!first.data) return <Loading />;
  const combined = new Map(
    [...first.data.posts, ...(extra?.posts || [])].map((p) => [
      p.eventId || p.id,
      { ...p, ...marks[p.id] },
    ]),
  );
  const posts = [...combined.values()].filter((p) =>
    section === "likes"
      ? p.liked
      : section === "bookmarks"
        ? p.bookmarked
        : true,
  );
  const cursor = extra ? extra.nextCursor : first.data.nextCursor;
  const loadMore = async () => {
    setBusy(true);
    setMoreError("");
    try {
      const response = await api(
        endpoint +
          (endpoint.includes("?") ? "&" : "?") +
          "cursor=" +
          encodeURIComponent(cursor),
      );
      setExtra((previous) => ({
        posts: [...(previous?.posts || []), ...response.posts],
        nextCursor: response.nextCursor,
      }));
    } catch (e) {
      setMoreError(e.message);
    } finally {
      setBusy(false);
    }
  };
  const filtered = Object.values(filters).some(Boolean);
  const [title, info] = filtered
    ? ["没有匹配的帖子", "试试其他关键词，或放宽日期和内容类型。"]
    : emptyLabels[section] || [
        "归档里还没有帖子",
        "添加账号、保存帖子链接，或导入已有的 JSON 归档。",
      ];
  return (
    <>
      {!posts.length && (
        <Empty
          title={title}
          info={info}
          clear={filtered ? path : null}
          manage={!filtered && (section === "" || section === "media")}
        />
      )}
      <div className="divide-y divide-line border-b border-line bg-canvas empty:hidden">
        {posts.map((p) => (
          <PostCard
            key={p.eventId || p.id}
            remember={(postId) => rememberFeed(endpoint, postId, extra)}
            post={p}
            onMarks={(id, values) => {
              setMarks((old) => ({ ...old, [id]: { ...old[id], ...values } }));
              if (
                (section === "likes" && values.liked === false) ||
                (section === "bookmarks" && values.bookmarked === false)
              )
                updateCount();
            }}
          />
        ))}
      </div>
      {cursor && (
        <div className="mx-auto mt-5 text-center">
          <button className={button} disabled={busy} onClick={loadMore}>
            <Icon icon="lucide:chevron-down" size={16} />
            {busy ? "读取中…" : "加载更多"}
          </button>
          {moreError && <ErrorBox text={moreError} />}
        </div>
      )}
    </>
  );
}

export function Feed({ section, id, filters, revision, retry }) {
  const path = section === "authors" ? authorUrl(id) : "/" + section;
  const endpoint = queryPath("/feed", {
    ...filters,
    owner: section === "authors" ? id : undefined,
    author: filters.author?.replace(/^@/, ""),
    kind: section === "media" ? "media" : filters.kind,
    collection: { likes: "liked", bookmarks: "bookmarked" }[section],
  });
  const first = useResource(endpoint, revision);
  const [count, setCount] = useState(null);
  async function updateCount() {
    try {
      const data = await api(endpoint);
      setCount({
        endpoint,
        revision,
        total: data.total ?? (!data.nextCursor ? data.posts.length : null),
      });
    } catch {
      /* Keep the last confirmed count while offline. */
    }
  }
  return (
    <>
      <Filters
        section={section}
        id={id}
        filters={filters}
        key={JSON.stringify(filters)}
        total={
          (count?.endpoint === endpoint && count.revision === revision
            ? count.total
            : null) ??
          first.data?.total ??
          (first.data && !first.data.nextCursor
            ? first.data.posts.length
            : null)
        }
        loading={!first.data && !first.error}
      />
      <FeedResults
        updateCount={updateCount}
        first={first}
        key={endpoint + ":" + revision}
        endpoint={endpoint}
        section={section}
        filters={filters}
        path={path}
        revision={revision}
        retry={retry}
      />
    </>
  );
}

export function PostDetail({ id, revision, retry }) {
  const { data, error } = useResource(postUrl(id), revision);
  useEffect(() => {
    if (!data) return;
    const anchor = window.location.hash.slice(1);
    if (anchor !== "versions" && anchor !== "replies") return;
    const el = document.getElementById(anchor);
    if (!el) return;
    if (anchor === "versions") el.open = true;
    el.scrollIntoView();
  }, [data]);
  const [marks, setMarks] = useState({});
  const onMarks = (id, value) =>
    setMarks((old) => ({ ...old, [id]: { ...old[id], ...value } }));
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [removeError, setRemoveError] = useState("");
  const preview = useResource(confirm ? postUrl(id) + "/deletion-preview" : null);
  const router = useRouter();
  async function remove() {
    setBusy(true);
    setRemoveError("");
    try {
      await mutate(postUrl(id), "DELETE");
      router.replace("/");
    } catch (e) {
      setRemoveError(e.message);
      setBusy(false);
    }
  }
  return (
    <>
      {error ? (
        <ErrorBox text={error} retry={retry} />
      ) : !data ? (
        <Loading />
      ) : (
        <>
          <PostCard
            detail
            post={{ ...data.post, ...marks[id] }}
            onMarks={onMarks}
          />
          <section
            id="replies"
            className="mt-5 scroll-mt-16 space-y-3 [&>article]:bg-canvas"
          >
            <h2 className={smallHeading + " px-4"}>
              <Icon icon="lucide:message-square" size={17} />
              已归档的回复
            </h2>
            {data.replies.length ? (
              data.replies.map((p) => (
                <PostCard
                  key={p.id}
                  post={{ ...p, ...marks[p.id] }}
                  onMarks={onMarks}
                />
              ))
            ) : (
              <p className={muted + " px-4"}>尚未归档回复。</p>
            )}
          </section>
          <details
            id="versions"
            className={
              panel +
              " mt-6 px-4 py-3 [&_summary]:text-sm [&_summary]:font-semibold [&_summary_svg]:mx-1 [&_summary_svg]:inline [&_summary_span]:ml-1 [&_summary_span]:text-secondary [&>div]:mt-3 [&>div]:border-t [&>div]:border-line [&>div]:pt-3 [&_time]:text-xs [&_time]:text-secondary [&_p]:text-sm [&_p]:whitespace-pre-wrap [&_p]:wrap-anywhere"
            }
          >
            <summary>
              <Icon icon="lucide:clock" size={16} />
              历史版本 <span>{data.versions.length}</span>
            </summary>
            {data.versions.length ? (
              data.versions.map((v, i) => (
                <div key={v.observedAt + ":" + i}>
                  <time>{dateLabel(v.observedAt, true)}</time>
                  <p>{v.text}</p>
                </div>
              ))
            ) : (
              <p className={muted}>尚无历史版本。</p>
            )}
          </details>
          <div className="mx-4 my-6">
            {confirm ? (
              <div className="rounded-lg border border-danger/35 bg-canvas p-3.5 [&>p]:mb-2 [&>button+button]:ml-2">
                <p>确定从本地归档删除这条帖子？</p>
                {preview.data?.sharedObjects !== undefined && (
                  <p className={muted}>
                    保留 {preview.data.sharedObjects} 份共享文件，预计回收 {preview.data.reclaimableObjects} 份文件（{preview.data.reclaimableBytes.toLocaleString()} 字节）。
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
                  className={button + " text-danger"}
                  disabled={busy}
                  onClick={remove}
                >
                  确认删除
                </button>
              </div>
            ) : (
              <button className={textButton} onClick={() => setConfirm(true)}>
                <Icon icon="lucide:trash-2" size={14} />
                从归档删除
              </button>
            )}
            {removeError && <ErrorBox text={removeError} />}
          </div>
        </>
      )}
    </>
  );
}
