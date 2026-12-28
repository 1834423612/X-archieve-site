"use client";

import { useEffect, useRef, useState } from "react";
import { dateLabel, kinds, localMedia, queryPath, useResource } from "./client";
import { forgetPosts } from "./reading-position";
import { useViewState } from "./useViewMemory";
import {
  button,
  field,
  iconButton,
  muted,
  primary,
  textButton,
} from "./styles";
import { AuthorName, Avatar, ErrorBox, Loading } from "./Shared";
import Icon from "./Icon";
import DeletionReview from "./DeletionReview";

const limit = 100;
const authorPageSize = 20;
const check = "size-5 shrink-0 cursor-pointer accent-accent";

function Identity({ author }) {
  return (
    <>
      <Avatar author={author} small />
      <span className="min-w-0 flex-1 text-left leading-5">
        <b className="block truncate">
          <AuthorName author={author} />
        </b>
        <span className="block truncate text-sm text-secondary">
          {author.handle ? "@" + author.handle : author.id}
        </span>
      </span>
    </>
  );
}

function PostRow({ post, checked, disabled, toggle }) {
  const photos =
    post.media?.filter((m) => m.kind === "image" && localMedia(m.url)) || [];
  return (
    <li className="flex items-center gap-1 px-4 hover:bg-hover has-checked:bg-accent/5">
      <label className="flex min-h-14 min-w-0 flex-1 cursor-pointer items-center gap-3 py-3">
        <input
          className={check}
          type="checkbox"
          checked={checked}
          disabled={disabled}
          onChange={toggle}
        />
        <span className="min-w-0 flex-1">
          <span className="flex flex-wrap items-center gap-x-1.5 text-[13px] text-secondary">
            {dateLabel(post.createdAt)}
            <span>{kinds[post.kind] || "帖子"}</span>
            {post.liked && <span className="text-liked">已喜欢</span>}
            {post.bookmarked && <span className="text-link">已加书签</span>}
          </span>
          <span
            dir="auto"
            className="line-clamp-3 whitespace-pre-wrap wrap-anywhere"
          >
            {post.text || post.article || post.id}
          </span>
          {!!post.media?.length && (
            <span className="text-[13px] text-secondary">
              {post.media.length} 个附件
            </span>
          )}
        </span>
        {photos.length > 0 && (
          <img
            src={localMedia(photos[0].url)}
            alt=""
            loading="lazy"
            className="size-12 shrink-0 rounded-lg bg-surface object-cover"
          />
        )}
      </label>
      <a
        className={iconButton + " shrink-0"}
        href={"/posts/" + encodeURIComponent(post.id)}
        target="_blank"
        rel="noopener noreferrer"
        title="在新标签页查看帖子"
        aria-label={"查看帖子 " + post.id + "（新标签页）"}
      >
        <Icon icon="lucide:arrow-up-right" size={18} />
      </a>
    </li>
  );
}

function Selection({ path, author, filters, refresh, inline }) {
  const [cursors, setCursors] = useState([]);
  const [revision, reload] = useState(0);
  const [selection, setSelection] = useState(new Map());
  const [review, setReview] = useState(false);
  const [feedback, setFeedback] = useState("");
  const toolbar = useRef(null);
  const { error, data } = useResource(
    queryPath(path, { ...filters, cursor: cursors.at(-1) }),
    revision,
  );
  const rows =
    data?.posts?.filter(
      (p) =>
        p.author?.id === author.id &&
        p.kind !== "repost" &&
        typeof p.id === "string",
    ) || [];
  const selected = rows.filter((p) => selection.has(p.id)).length;
  const all = !!rows.length && selected === rows.length;
  const over = selection.size + rows.length - selected > limit;
  function toggle(posts, remove) {
    const next = new Map(selection);
    for (const post of posts) {
      if (remove) next.delete(post.id);
      else next.set(post.id, post);
    }
    if (next.size <= limit) setSelection(next);
    setFeedback("");
  }
  function turn(pages) {
    setCursors(pages);
    if (inline) inline.scroller.current?.scrollTo(0, 0);
    else toolbar.current?.scrollIntoView({ block: "start" });
  }
  function done(result) {
    if (inline) return inline.done(result);
    forgetPosts(result.excluded);
    setReview(false);
    setSelection(new Map());
    setCursors([]);
    setFeedback(
      "已删除 " +
        result.excluded.length +
        " 条帖子并加入排除记录。可在「整理归档」查看回收进度。",
    );
    reload((n) => n + 1);
    refresh();
  }
  return (
    <>
      <div
        ref={toolbar}
        className={
          "sticky z-10 flex scroll-mt-14 flex-wrap items-center justify-between gap-2 border-y border-line bg-canvas/95 px-4 py-2 text-sm backdrop-blur-md " +
          (inline ? "top-0" : "top-[53px]")
        }
      >
        <label className="flex min-h-9 cursor-pointer items-center gap-2">
          <input
            type="checkbox"
            className={check}
            disabled={!rows.length || over}
            checked={all}
            ref={(el) => {
              if (el) el.indeterminate = selected > 0 && !all;
            }}
            onChange={() => toggle(rows, all)}
          />
          全选本页
        </label>
        <div
          className={
            "flex items-center gap-2 " +
            (inline ? "max-[470px]:w-full max-[470px]:justify-between" : "")
          }
        >
          {(!!selection.size || inline) && (
            <button
              className={textButton + " min-h-9 disabled:text-secondary"}
              onClick={() => {
                setSelection(new Map());
                setFeedback("");
              }}
              disabled={!selection.size}
            >
              清空
            </button>
          )}
          {inline?.addPosts && (
            <button
              className={button + " px-3!"}
              disabled={!selection.size}
              onClick={() => {
                if (!inline.addPosts(Array.from(selection.values()))) {
                  inline.scroller.current?.scrollTo(0, 0);
                  setFeedback(
                    "未能加入多选。请确认帖子仍在归档中，合计最多选择 " +
                      limit +
                      " 条。",
                  );
                }
              }}
            >
              加入多选
            </button>
          )}
          <button
            className={button + " text-danger!"}
            disabled={!selection.size || !data}
            onClick={() => setReview(true)}
          >
            预览删除（{selection.size}）
          </button>
        </div>
      </div>
      <div className="px-4">
        {feedback && (
          <p
            role={inline ? "alert" : "status"}
            className={"pt-3 text-sm " + (inline ? "text-danger" : "text-link")}
          >
            {feedback}
          </p>
        )}
        {data && (
          <p className="pt-2 text-[13px] text-secondary">
            共 {data.total.toLocaleString()} 条 · 可跨页选择，最多 {limit} 条
          </p>
        )}
        {error && <ErrorBox text={error} retry={() => reload((n) => n + 1)} />}
      </div>
      {!error && !data ? (
        <Loading />
      ) : (
        data && (
          <>
            {rows.length ? (
              <ul className="divide-y divide-line" aria-label="作者的帖子">
                {rows.map((p) => (
                  <PostRow
                    key={p.id}
                    post={p}
                    checked={selection.has(p.id)}
                    disabled={!selection.has(p.id) && selection.size >= limit}
                    toggle={() => toggle([p], selection.has(p.id))}
                  />
                ))}
              </ul>
            ) : (
              <p className={muted + " p-4"}>没有符合条件的帖子。</p>
            )}
            {(!!cursors.length || !!data.nextCursor) && (
              <div className="flex items-center justify-between border-t border-line px-4 py-2 text-sm text-secondary">
                <button
                  className={button}
                  disabled={!cursors.length}
                  onClick={() => turn(cursors.slice(0, -1))}
                >
                  上一页
                </button>
                第 {cursors.length + 1} 页
                <button
                  className={button}
                  disabled={!data.nextCursor}
                  onClick={() => turn([...cursors, data.nextCursor])}
                >
                  下一页
                </button>
              </div>
            )}
          </>
        )
      )}
      {review && (
        <DeletionReview
          {...{ author, selection, done }}
          path={inline ? "/cleanup" : path}
          close={() => setReview(false)}
        />
      )}
    </>
  );
}

export function AuthorPosts({ author, change, refresh, inline }) {
  const id = encodeURIComponent(author.id);
  const path = inline
    ? "/cleanup/authors/" + id
    : "/accounts/" + id + "/cleanup";
  const [filters, setFilters] = useState({});
  return (
    <>
      {!inline && (
        <div className="flex items-center gap-3 px-4 pb-2">
          <Identity author={author} />
          <button className={button} onClick={change}>
            更换作者
          </button>
        </div>
      )}
      <p className={muted + " px-4"}>
        {inline
          ? "仅显示本人发布的帖子，不含转帖。更改筛选会清空本次选择。"
          : "只列出本人发布的内容，不含转帖。切换作者或筛选条件会清空选择。"}
      </p>
      <form
        className="flex items-center gap-2 px-4 py-3"
        onSubmit={(e) => {
          e.preventDefault();
          const form = new FormData(e.currentTarget);
          setFilters({ q: form.get("q").trim(), kind: form.get("kind") });
        }}
      >
        <input
          className={field + " mt-0! flex-1"}
          type="search"
          name="q"
          placeholder="搜索帖子正文"
          aria-label="搜索帖子正文"
        />
        <select
          name="kind"
          aria-label="筛选帖子类型"
          className={field + " mt-0! w-auto! px-2! max-w-24"}
        >
          <option value="">全部</option>
          {["original", "reply", "media", "article", "quote"].map((k) => (
            <option key={k} value={k}>
              {kinds[k]}
            </option>
          ))}
        </select>
        <button className={primary + " shrink-0 px-3!"} type="submit">
          筛选
        </button>
      </form>
      <Selection
        key={JSON.stringify(filters)}
        {...{ path, author, filters, refresh, inline }}
      />
    </>
  );
}

function Picker({ initialId, refresh }) {
  const [id, setId] = useViewState("cleanup-author-" + initialId, initialId);
  const [term, setTerm] = useViewState("cleanup-search", "");
  const [shown, setShown] = useViewState("cleanup-shown", authorPageSize);
  const [revision, reload] = useState(0);
  const { error, data } = useResource("/accounts", revision);
  if (error)
    return (
      <div className="px-4 pb-3">
        <ErrorBox text={error} retry={() => reload((n) => n + 1)} />
      </div>
    );
  if (!data) return <Loading />;
  const authors = data.accounts.filter((a) => a.id);
  const current = authors.find((a) => a.id === id);
  if (current)
    return (
      <AuthorPosts
        key={current.id}
        author={current}
        refresh={refresh}
        change={() => {
          setTerm("");
          setShown(authorPageSize);
          setId(null);
        }}
      />
    );
  const query = term.trim().replace(/^@/, "").toLowerCase();
  const list = authors.filter((a) =>
    [a.name, a.handle, a.id].some((s) => s?.toLowerCase().includes(query)),
  );
  return (
    <>
      <div className="px-4 pb-2">
        <input
          type="search"
          aria-label="查找归档作者"
          placeholder="搜索名字、@用户名或账号 ID"
          value={term}
          onChange={(e) => {
            setTerm(e.target.value);
            setShown(authorPageSize);
          }}
          className={field + " mt-0! rounded-full!"}
        />
        {id && (
          <p className={muted + " pt-2"}>找不到这位归档作者，请重新选择。</p>
        )}
      </div>
      <ul
        key={query}
        className="max-h-72 divide-y divide-line overflow-y-auto overscroll-contain"
        aria-label="选择作者"
      >
        {list.slice(0, shown).map((a) => (
          <li key={a.id}>
            <button
              className="flex w-full items-center gap-3 px-4 py-2 hover:bg-hover focus-visible:-outline-offset-2"
              onClick={() => setId(a.id)}
            >
              <Identity author={a} />
              <Icon
                icon="lucide:chevron-right"
                size={16}
                className="text-secondary"
              />
            </button>
          </li>
        ))}
        {list.length > shown && (
          <li>
            <button
              className={textButton + " w-full min-h-11"}
              onClick={() => setShown((n) => n + authorPageSize)}
            >
              显示更多作者（剩余 {list.length - shown} 位）
            </button>
          </li>
        )}
      </ul>
      {!list.length && (
        <p className={muted + " px-4 pb-3"}>没有匹配的归档作者。</p>
      )}
    </>
  );
}

export default function AuthorCleanup({ refresh }) {
  const detail = useRef(null);
  const [open, setOpen] = useViewState("cleanup-open", false);
  const [initialId, setInitialId] = useState(null);
  useEffect(() => {
    function followHash() {
      const match = /^#cleanup(?:-(\d+))?$/.exec(window.location.hash);
      if (!match) return;
      setInitialId(match[1] || null);
      detail.current.open = true;
      detail.current.scrollIntoView({ block: "start" });
    }
    followHash();
    window.addEventListener("hashchange", followHash);
    return () => window.removeEventListener("hashchange", followHash);
  }, []);
  return (
    <details
      id="cleanup"
      open={open}
      ref={detail}
      onToggle={(e) => setOpen(e.currentTarget.open)}
      className="group/cleanup scroll-mt-14 border-b border-line"
    >
      <summary className="flex min-h-14 list-none items-center gap-3 px-4 text-[17px] font-bold transition-colors hover:bg-hover">
        <Icon icon="lucide:list-checks" />
        按作者清理帖子
        <Icon
          icon="lucide:chevron-down"
          className="ml-auto text-secondary motion-safe:transition-transform group-open/cleanup:rotate-180"
          size={18}
        />
      </summary>
      {open && <Picker key={initialId} {...{ initialId, refresh }} />}
    </details>
  );
}
