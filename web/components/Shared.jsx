"use client";

import Link from "next/link";
import { useState } from "react";
import Icon from "./Icon";
import { useAuthorAliases, useSession } from "./SessionGate";
import { button, primary, textButton } from "./styles";
import { localMedia } from "./client";
import { openProfile } from "./reading-position";

export function UnavailableReply({ reason, panel = false, above = false }) {
  if (above) {
    const message = {
      deleted: "这个帖子已被其作者删除。",
      protected: "这个帖子的内容受限。",
      suspended: "这个帖子的作者账号已停用。",
    }[reason] || "这个帖子在原站暂不可用。";
    return (
      <div className="relative px-3 pt-3 pb-2">
        <p role="note" className="rounded-lg border border-line bg-hover px-4 py-3 text-center text-[15px] leading-5 text-secondary">
          {message}
        </p>
        <span aria-hidden="true" className="absolute -bottom-3 left-[35px] h-3 w-0.5 bg-outline" />
      </div>
    );
  }
  const label =
    reason === "protected"
      ? "该帖子受保护"
      : reason === "deleted"
        ? "该帖子已被删除"
        : reason === "suspended"
          ? "该账号已停用"
          : "该帖子暂不可用";
  return (
    <div
      className={
        "border-line px-4 py-3 " +
        (panel ? "border-b" : "not-first-of-type:border-t")
      }
    >
      <p
        role="note"
        className="flex items-center gap-2 rounded-2xl border border-line bg-hover px-4 py-3 text-[15px] leading-5 text-secondary"
      >
        <Icon
          icon={reason === "protected" ? "archive:lock" : "lucide:info"}
          size={17}
        />
        {label}
      </p>
    </div>
  );
}

function VerifiedBadge({ author }) {
  const verification = author?.profile?.verification;
  if (verification?.verified !== true) return null;
  const tone =
    verification.type === "organization"
      ? "#cb9207"
      : verification.type === "government"
        ? "#8295a7"
        : "#1d9bf0";
  return (
    <svg
      role="img"
      aria-label="认证账号"
      viewBox="0 0 24 24"
      className="ms-1 inline-block size-[1.06em] shrink-0 align-[-.18em]"
      fill={tone}
    >
      <path d="M12 1a4 4 0 0 1 3.1 1.5 4.1 4.1 0 0 1 5.3 3.9A4.1 4.1 0 0 1 22 12a4.1 4.1 0 0 1-1.6 5.6 4.1 4.1 0 0 1-5.3 3.9 4 4 0 0 1-6.2 0 4.1 4.1 0 0 1-5.3-3.9A4.1 4.1 0 0 1 2 12a4.1 4.1 0 0 1 1.6-5.6 4.1 4.1 0 0 1 5.3-3.9A4 4 0 0 1 12 1Z" />
      <path
        d="m7 12 3.3 3.3 6.8-7"
        stroke="#fff"
        strokeWidth="2.6"
        fill="none"
      />
    </svg>
  );
}

export function AuthorName({ author, children, wrap = false }) {
  const aliases = useAuthorAliases();
  const note = author?.id && aliases[author.id];
  const original = children ?? author?.name;
  const name = note && original && !Array.isArray(original)
    ? <><bdi>{note}</bdi>（{original}）</>
    : original;
  const locked = author?.accountStatus
    ? author.accountStatus === "protected"
    : author?.protected === true || author?.remoteState === "protected";
  if (!locked && !author?.profile?.verification?.verified) return name;
  const badge = (
    <>
      <VerifiedBadge author={author} />
      {locked && (
        <span
          className="ms-1 inline-flex shrink-0 align-[-0.15em]"
          role="img"
          aria-label="受保护账号"
          title="受保护账号"
        >
          <Icon icon="archive:lock" size="1.1em" />
        </span>
      )}
    </>
  );
  if (wrap)
    return (
      <span dir="auto">
        {name}
        {badge}
      </span>
    );
  return (
    <span className="inline-flex max-w-full min-w-0 items-center align-bottom">
      <span dir="auto" className="truncate">
        {name}
      </span>
      {badge}
    </span>
  );
}

export function organizationAvatar(author) {
  const check = author?.profile?.verification;
  return check?.verified === true && check.type === "organization";
}

export function Avatar({ author, small = false, large = false }) {
  const url =
    localMedia(author.avatar) ||
    (/^https:\/\/pbs\.twimg\.com\/profile_images\/\d+\/[\w.-]+$/.test(
      author.previewAvatar,
    )
      ? author.previewAvatar
      : null);
  const colors = [
    "#0067a2",
    "#167258",
    "#af4363",
    "#6851a3",
    "#84521d",
    "#33547c",
  ];
  const tone =
    Array.from(String(author.id || author.name || "?")).reduce(
      (n, c) => n + c.codePointAt(0),
      0,
    ) % colors.length;

  const [failed, setFailed] = useState(null);
  return (
    <span
      className={
        "grid shrink-0 place-items-center overflow-hidden bg-avatar font-bold text-white [&_img]:size-full [&_img]:object-cover " +
        (organizationAvatar(author) ? "rounded-[12%] " : "rounded-full ") +
        (large
          ? "size-full text-[clamp(28px,6vw,48px)]"
          : small
            ? "size-8 text-sm"
            : "size-10 text-[17px]")
      }
      style={{ backgroundColor: colors[tone] }}
      aria-hidden="true"
    >
      {url && failed !== url ? (
        <img
          alt=""
          referrerPolicy="no-referrer"
          src={url}
          loading="lazy"
          decoding="async"
          onError={() => setFailed(url)}
        />
      ) : (
        author.avatarInitial ||
        Array.from(author.name || author.handle || "?")[0]
      )}
    </span>
  );
}

export function AuthorIdentity({
  author,
  handle,
  fallback,
  fallbackAvatar,
  href,
  trailing,
  stacked = false,
  as: Container = "div",
  linkClassName = "",
  children,
}) {
  const user = (author?.handle || handle || "").replace(/^@/, "");
  const username = user ? "@" + user : "";
  const title = author?.name?.trim() || username || fallback || "未知作者";
  const label = (
    <span
      className={stacked ? "block" : "flex flex-wrap items-baseline gap-x-1.5"}
    >
      <b
        title={title}
        className="block min-w-0 max-w-full truncate text-content"
      >
        <AuthorName author={author}>{title}</AuthorName>
      </b>
      {username && title !== username && (
        <span className="block min-w-0 wrap-anywhere text-secondary">
          {username}
        </span>
      )}
    </span>
  );
  const image =
    author || !fallbackAvatar ? (
      <Avatar author={author ?? { id: user, handle: user }} />
    ) : (
      fallbackAvatar
    );
  return (
    <Container className="relative flex min-h-10 min-w-0 flex-1 items-start gap-3 pl-[52px]">
      {!href && <span className="absolute left-0 top-0">{image}</span>}
      <Container className="min-w-0 flex-1">
        <span className="flex items-start justify-between gap-2 text-[15px] leading-5">
          {href ? (
            <Link
              href={href}
              prefetch={false}
              onNavigate={(event) => openProfile(event, href)}
              className={"block min-w-0 hover:[&_b]:underline " + linkClassName}
            >
              <span className="absolute left-0 top-0 rounded-full hover:brightness-90">
                {image}
              </span>
              {label}
            </Link>
          ) : (
            <span className="min-w-0">{label}</span>
          )}
          {trailing}
        </span>
        {children}
      </Container>
    </Container>
  );
}

export function Loading() {
  return (
    <div
      className="flex gap-3 px-4 py-5 text-secondary motion-safe:animate-pulse"
      role="status"
    >
      <span className="size-10 shrink-0 rounded-full bg-current/10" />
      <span className="flex flex-1 flex-col gap-2.5 pt-1">
        <span className="h-3 w-2/5 rounded-full bg-current/15" />
        <span className="h-3 w-full rounded-full bg-current/10" />
        <span className="h-3 w-2/3 rounded-full bg-current/10" />
      </span>
      <span className="sr-only">正在读取归档…</span>
    </div>
  );
}
export function ErrorBox({ text, retry }) {
  return (
    <div
      className="mt-3 flex flex-wrap items-center gap-2 rounded-lg bg-danger/10 px-3 py-2 text-[13px] wrap-anywhere text-danger"
      role="alert"
    >
      <span>{text}</span>
      {retry && (
        <button type="button" className={textButton} onClick={retry}>
          重试
        </button>
      )}
    </div>
  );
}

export function Empty({ title, info, manage = false, clear }) {
  const { admin } = useSession();
  return (
    <div className="mx-auto max-w-[384px] px-8 py-10 [&>h2]:text-[30px] [&>h2]:leading-9 [&>h2]:font-extrabold [&>p]:mt-2 [&>p]:mb-6 [&>p]:text-secondary">
      <h2>{title}</h2>
      <p>{info}</p>
      {manage && (
        <Link href={admin ? "/manage" : "/account-import"} className={primary}>
          <Icon icon="lucide:plus" size={16} />
          {admin ? "添加归档" : "X 绑定与导入"}
        </Link>
      )}
      {clear && (
        <Link className={button} href={clear}>
          清除筛选
        </Link>
      )}
    </div>
  );
}
