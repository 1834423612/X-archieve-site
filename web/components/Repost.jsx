import { AuthorLink } from "./AuthorCard";
import Icon from "./Icon";
import { AuthorName } from "./Shared";
import { dateLabel } from "./client";

// An event identifies a particular person's repost. Marks, deletion and
// shared links still use the canonical post ID.
function repostEvent(post) {
  return post?.kind === "repost" && /^[1-9]\d{0,18}$/.test(post.eventId)
    ? post.eventId
    : null;
}

export function postUrl(id, eventId) {
  return "/posts/" + encodeURIComponent(id) + (eventId ? "?eventId=" + eventId : "");
}

export function postEventUrl(post) {
  return postUrl(post.id, repostEvent(post));
}

export function clipKey(post) {
  const eventId = repostEvent(post);
  return eventId ? "repost-" + eventId : post?.id;
}

// Replies and swipe previews need the original handle even when it is
// already used as the primary label in the byline.
export function postAuthor(post) {
  return post?.repostAuthor ?? post?.author;
}

// Standard events already carry the original author. A legacy snapshot
// belongs to the reposter, so keep its event identity out of the byline.
export function postByline(post) {
  const original = post?.repostAuthor;
  if (!original) return post;
  return {
    author: original.name
      ? original
      : {
          ...original,
          name: original.handle ? "@" + original.handle : "原帖作者不可用",
          avatarInitial: original.handle?.[0]?.toUpperCase() || "?",
          handle: null,
        },
    createdAt: post.repostCreatedAt ?? null,
  };
}

export function RepostHeader({ post, onClick, compact, overlay, embedded }) {
  if (post.kind !== "repost" && !post.repostAuthor) return null;
  const owner = post.owner || (post.repostAuthor && post.author);
  const label = (
    <>
      <span className="min-w-0 truncate">
        <AuthorName author={owner} />
      </span>
      <span className="shrink-0">{owner?.name ? "已转帖" : "转帖"}</span>
    </>
  );
  const row = "inline-flex min-w-0 items-center gap-1";
  const eventAt = post.eventAt ?? (post.repostAuthor ? post.createdAt : null);
  return (
    <div
      className={
        "mb-1 flex min-w-0 items-center gap-2 text-[13px] leading-4 font-bold " +
        (compact ? "" : "pl-6 ") +
        (overlay ? "text-white/90 drop-shadow" : "text-secondary")
      }
      title={eventAt ? dateLabel(eventAt, true) : undefined}
    >
      <Icon icon="lucide:repeat-2" size={16} />
      {owner?.id && !embedded ? (
        <AuthorLink
          className={row + " hover:underline"}
          author={owner}
          onClick={onClick}
        >
          {label}
        </AuthorLink>
      ) : (
        <span className={row}>{label}</span>
      )}
    </div>
  );
}
