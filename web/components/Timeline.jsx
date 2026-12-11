"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useLayoutEffect, useRef, useState } from "react";
import Icon from "./Icon";
import Share from "./Share";
import { rememberFeed, returnPosition, cameFromFeed } from "./reading-position";
import {
  button,
  field,
  iconButton,
  identity,
  muted,
  panel,
  smallHeading,
  textButton,
} from "./styles";
import { api, dateLabel, mutate, queryPath, useResource } from "./client";
import { Avatar, Empty, ErrorBox, Loading, MediaGrid } from "./Shared";

const related =
  "inline-flex items-center gap-1.5 py-1 text-[13px] text-iris-dark hover:underline";
const postUrl = (id) => "/posts/" + encodeURIComponent(id);
const authorUrl = (id) => "/authors/" + encodeURIComponent(id);
const emptyLabels = {
  bookmarks: ["还没有书签", "点击帖子下方的书签图标，保存稍后想读的内容。"],
  likes: ["还没有喜欢的帖子", "点击帖子下方的爱心，可以在这里再次找到它。"],
  media: ["还没有归档媒体", "导入包含图片或视频的帖子后，可在这里浏览。"],
  authors: ["还没有这位作者的帖子", "已归档的作者内容会显示在这里。"],
};

function Filters({ section, id, filters }) {
  const router = useRouter();
  const form = useRef(null);
  const path = section === "authors" ? authorUrl(id) : "/" + section;
  const [expanded, setExpanded] = useState(
    Boolean(filters.since || filters.until || filters.author),
  );
  const kind = filters.kind || "";
  const choices =
    section === "media"
      ? []
      : [
          ["", "全部"],
          ["original", "原创"],
          ["reply", "回复"],
          ["repost", "转帖"],
          ["article", "文章"],
        ];
  return (
    <div className="sticky top-0 z-10 border-b border-stroke bg-white/95 px-3.5 backdrop-blur rail:px-5">
      <div className="flex min-h-11 items-center justify-between gap-2.5">
        <div
          className="flex min-w-0 items-stretch flex-1 self-stretch justify-between gap-1 overflow-x-auto rail:justify-start rail:gap-7"
          aria-label="内容类型"
        >
          {choices.map(([value, name]) => (
            <Link
              key={value}
              className="inline-flex min-h-10 min-w-9 shrink-0 items-center justify-center border-b-2 border-transparent px-1 text-[13px] text-dim hover:text-iris-dark aria-[current=page]:border-iris aria-[current=page]:font-semibold aria-[current=page]:text-iris-dark rail:text-sm"
              aria-current={kind === value ? "page" : undefined}
              prefetch={false}
              onClick={() => {
                if (section === "")
                  document.cookie = `archive_timeline_kind=${value || "all"}; Path=/; Max-Age=31536000; SameSite=Strict`;
              }}
              href={queryPath(path, {
                ...filters,
                kind: section === "" ? value || "all" : value,
              })}
            >
              {name}
            </Link>
          ))}
        </div>
        <button
          type="button"
          className={
            iconButton +
            " w-auto gap-1.5 px-2 text-xs aria-expanded:bg-lilac aria-expanded:text-iris-dark [&>span]:hidden rail:[&>span]:inline"
          }
          aria-expanded={expanded}
          aria-label="筛选条件"
          onClick={() => setExpanded(!expanded)}
        >
          <Icon icon="lucide:list-filter" size={17} />
          <span>筛选</span>
        </button>
      </div>
      {expanded && (
        <form
          className="flex flex-wrap items-end gap-2.5 pt-3.5 [&_label]:min-w-0 [&_label]:flex-[1_1_115px] [&_label]:text-xs [&_label]:text-dim"
          ref={form}
          onSubmit={(event) => {
            event.preventDefault();
            const values = Object.fromEntries(
              new FormData(event.currentTarget),
            );
            const until = event.currentTarget.elements.until;
            if (values.since && values.until && values.since > values.until) {
              until.setCustomValidity("结束日期不能早于起始日期");
              until.reportValidity();
              return;
            }
            router.push(queryPath(path, { ...filters, ...values }));
          }}
          onChange={() => form.current?.elements.until.setCustomValidity("")}
        >
          {section !== "authors" && (
            <label>
              作者
              <input
                className={field}
                name="author"
                defaultValue={filters.author}
                placeholder="@用户名"
              />
            </label>
          )}
          <label>
            起始日期
            <input
              className={field}
              type="date"
              name="since"
              defaultValue={filters.since}
            />
          </label>
          <label>
            结束日期
            <input
              className={field}
              type="date"
              name="until"
              defaultValue={filters.until}
            />
          </label>
          <button className={button} type="submit">
            应用筛选
          </button>
          <Link className={textButton} href={queryPath(path, { q: filters.q })}>
            清除
          </Link>
        </form>
      )}
    </div>
  );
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
  const authorInfo = (
    <>
      <span>
        <b>{author.name}</b>
        {author.handle && <small>@{author.handle}</small>}
      </span>
    </>
  );
  const authorClass =
    identity +
    " max-w-[73%] [&_b]:truncate [&_b]:text-[15px] [&_small]:truncate [&_small]:text-[13px] [&_small]:text-dim [&>span:last-child]:flex [&>span:last-child]:items-baseline [&>span:last-child]:gap-1.5";
  return (
    <article
      className={
        "relative min-w-0 bg-white px-3.5 py-3 rail:px-5 " +
        (detail
          ? "border-b border-stroke"
          : "cursor-pointer hover:bg-[#fafafa]")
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
          remember(decodeURIComponent(href.slice(7)));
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
        <div className="mb-3 flex items-center gap-1.5 text-xs text-dim [&_time]:ml-auto">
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
      <div className="grid grid-cols-[38px_minmax(0,1fr)] items-start gap-2.5">
        {author.id ? (
          <Link href={authorUrl(author.id)} aria-label="查看作者主页">
            <Avatar author={author} />
          </Link>
        ) : (
          <Avatar author={author} />
        )}
        <div className="min-w-0">
          <header className="flex items-baseline justify-between gap-2">
            {author.id ? (
              <Link className={authorClass} href={authorUrl(author.id)}>
                {authorInfo}
              </Link>
            ) : (
              <div className={authorClass}>{authorInfo}</div>
            )}
            <Link
              className="shrink-0 text-[11px] text-dim hover:underline rail:text-xs"
              href={postUrl(post.id)}
            >
              <time dateTime={post.createdAt || undefined}>
                {dateLabel(post.createdAt, detail)}
              </time>
            </Link>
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
                className="my-1 block leading-relaxed whitespace-pre-wrap wrap-anywhere hover:text-[#49415d]"
              >
                {post.text}
              </Link>
            ))}
          {post.article &&
            (detail ? (
              <section className="mt-4 border-t border-stroke pt-3 [&_h2]:text-base [&_h2]:font-semibold [&_p]:mt-2 [&_p]:leading-loose [&_p]:whitespace-pre-wrap [&_p]:wrap-anywhere">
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
          <footer className="mt-1 flex max-w-lg items-center justify-between gap-3 [&>button]:inline-flex [&>button]:min-h-9 [&>button]:items-center [&>button]:gap-1.5 [&>button]:text-xs [&>button]:text-dim [&>button:hover]:text-iris-dark [&>button[aria-pressed=true]]:text-iris-dark [&>button[aria-pressed=true]_svg]:fill-violet-200">
            <button
              type="button"
              aria-label={post.liked ? "取消喜欢" : "喜欢这条帖子"}
              aria-pressed={Boolean(post.liked)}
              disabled={busy}
              onClick={() => toggle("liked")}
            >
              <Icon icon="lucide:heart" size={17} />
              <span>喜欢</span>
            </button>
            <button
              type="button"
              aria-label={post.bookmarked ? "移除书签" : "加入书签"}
              aria-pressed={Boolean(post.bookmarked)}
              disabled={busy}
              onClick={() => toggle("bookmarked")}
            >
              <Icon icon="lucide:bookmark" size={17} />
              <span>书签</span>
            </button>
            <Share post={post} busy={busy} toggle={toggle} />
            {!detail && (
              <Link
                className="inline-flex min-h-9 items-center gap-1 text-xs text-dim hover:text-iris-dark"
                href={postUrl(post.id)}
              >
                详情
                <Icon icon="lucide:arrow-up-right" size={14} />
              </Link>
            )}
          </footer>
          {error && <ErrorBox text={error} />}
        </div>
      </div>
    </article>
  );
}

function FeedResults({ endpoint, section, filters, path, revision, retry }) {
  const first = useResource(endpoint, revision);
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
      <div className="divide-y divide-stroke border-b border-stroke bg-white empty:hidden">
        {posts.map((p) => (
          <PostCard
            key={p.eventId || p.id}
            remember={(postId) => rememberFeed(endpoint, postId, extra)}
            post={p}
            onMarks={(id, values) =>
              setMarks((old) => ({ ...old, [id]: { ...old[id], ...values } }))
            }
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
    author: section === "authors" ? id : filters.author?.replace(/^@/, ""),
    kind: section === "media" ? "media" : filters.kind,
    collection: { likes: "liked", bookmarks: "bookmarked" }[section],
  });
  return (
    <>
      <Filters
        key={JSON.stringify(filters)}
        section={section}
        id={id}
        filters={filters}
      />
      <FeedResults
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
  const [marks, setMarks] = useState({});
  const onMarks = (id, value) =>
    setMarks((old) => ({ ...old, [id]: { ...old[id], ...value } }));
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [removeError, setRemoveError] = useState("");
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
      <div className="mb-3.5 flex items-center gap-2 [&_h1]:text-2xl [&_h1]:font-bold">
        <Link
          href="/"
          aria-label="返回时间线"
          className={iconButton}
          onClick={(e) => {
            if (cameFromFeed(id)) {
              e.preventDefault();
              router.back();
            }
          }}
        >
          <Icon icon="lucide:arrow-left" size={19} />
        </Link>
        <h1>帖子详情</h1>
      </div>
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
          <section className="mt-6 space-y-3 [&>article]:bg-white">
            <h2 className={smallHeading}>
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
              <p className={muted}>尚未归档回复。</p>
            )}
          </section>
          <details
            className={
              panel +
              " mt-6 px-4 py-3 [&_summary]:text-sm [&_summary]:font-semibold [&_summary_svg]:mx-1 [&_summary_svg]:inline [&_summary_span]:ml-1 [&_summary_span]:text-dim [&>div]:mt-3 [&>div]:border-t [&>div]:border-stroke [&>div]:pt-3 [&_time]:text-xs [&_time]:text-dim [&_p]:text-sm [&_p]:whitespace-pre-wrap [&_p]:wrap-anywhere"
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
          <div className="mt-6">
            {confirm ? (
              <div className="rounded-lg border border-rose-200 bg-white p-3.5 [&>p]:mb-2 [&>button+button]:ml-2">
                <p>确定从本地归档删除这条帖子？</p>
                <button
                  className={button}
                  disabled={busy}
                  onClick={() => setConfirm(false)}
                >
                  取消
                </button>
                <button
                  className={button + " text-rose-800"}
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
