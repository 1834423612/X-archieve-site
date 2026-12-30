"use client";

import Link from "next/link";
import { useState } from "react";
import AuthorCleanupButton from "./AuthorCleanupButton";
import Icon from "./Icon";
import ProfileBio from "./ProfileBio";
import ProfileFacts from "./ProfileFacts";
import { PostPopover } from "./PostMenus";
import { AuthorName, Avatar, organizationAvatar } from "./Shared";
import { localMedia, useResource } from "./client";
import { button } from "./styles";
import { openProfile } from "./reading-position";

function ProfilePreview({ author, close }) {
  // Fetch only for an open card. Responses never outlive the card or the viewer.
  const id = encodeURIComponent(author.id);
  const { data } = useResource("/accounts/" + id);
  const profile =
    String(data?.account?.id) === String(author.id)
      ? { ...author, ...data.account }
      : author;
  const [failed, setFailed] = useState(null);
  const banner = localMedia(profile.banner);
  return (
    <>
      <div className="h-32 overflow-hidden bg-outline">
        {banner && failed !== banner && (
          <img
            src={banner}
            alt=""
            className="size-full object-cover"
            onError={() => setFailed(banner)}
          />
        )}
      </div>
      <div className="px-4 pb-4">
        <div className="flex h-12 items-end justify-between gap-2">
          <Link
            href={"/authors/" + id}
            onNavigate={(event) => openProfile(event, "/authors/" + id)}
            prefetch={false}
            onClick={close}
            aria-label="查看作者头像和资料"
            className={
              "relative size-[76px] shrink-0 overflow-hidden border-4 border-canvas bg-canvas [&>span]:text-2xl! " +
              (organizationAvatar(profile) ? "rounded-[10%]" : "rounded-full")
            }
          >
            <Avatar author={profile} large />
          </Link>
          <div className="flex items-center gap-1.5">
            <AuthorCleanupButton author={profile} />
            <Link
              data-profile-action
              href={"/authors/" + id}
              onNavigate={(event) => openProfile(event, "/authors/" + id)}
              prefetch={false}
              onClick={close}
              className="inline-flex min-h-8 items-center rounded-full bg-content px-4 text-sm font-bold text-canvas transition-opacity hover:opacity-90"
            >
              作者主页
            </Link>
          </div>
        </div>
        <Link
          href={"/authors/" + id}
          onNavigate={(event) => openProfile(event, "/authors/" + id)}
          onClick={close}
          prefetch={false}
          className="block hover:[&_h3]:underline"
        >
          <h3 className="mt-4 line-clamp-2 text-[17px] leading-[22px] font-bold wrap-anywhere">
            <AuthorName author={profile} wrap />
          </h3>
          {profile.handle && (
            <p className="truncate text-sm text-secondary">@{profile.handle}</p>
          )}
        </Link>
        {profile.bio && (
          <p
            dir="auto"
            className="mt-3 line-clamp-3 text-[15px] leading-5 whitespace-pre-wrap wrap-anywhere"
          >
            <ProfileBio author={profile} onNavigate={close} />
          </p>
        )}
        <ProfileFacts author={profile} compact />
        {Number.isSafeInteger(profile.count) && (
          <div className="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-sm text-secondary tabular-nums">
            <span>
              <b className="text-content">
                {profile.count.toLocaleString("zh-CN")}
              </b>{" "}
              已归档
            </span>
            {profile.unavailablePosts > 0 && (
              <span>
                <b className="text-content">{profile.unavailablePosts}</b>{" "}
                原站不可用
              </span>
            )}
          </div>
        )}
        <Link
          className={button + " mt-3 w-full"}
          href={"/search?author=" + id}
          prefetch={false}
          onClick={close}
        >
          <Icon icon="lucide:search" size={17} />
          搜索此作者
        </Link>
      </div>
    </>
  );
}

// Links keep their original click/tap destination. Only the name button
// pins a card on click and opens the mobile bottom sheet.
export function AuthorCard({ author, children }) {
  if (!author?.id)
    return (
      children?.({}) ?? (
        <b className="min-w-0 truncate">
          <AuthorName author={author} />
        </b>
      )
    );
  return (
    <PostPopover
      preview
      name="作者资料"
      label={
        (author.name || author.handle || author.id) +
        "的作者资料" +
        (author.protected ? "，受保护账号" : "")
      }
      trigger={children || <AuthorName author={author} />}
      triggerClass="min-w-0 truncate text-left font-bold hover:underline"
    >
      {(close) => <ProfilePreview author={author} close={close} />}
    </PostPopover>
  );
}

export function AuthorLink({ author, children, ...props }) {
  const href = props.href ?? "/authors/" + encodeURIComponent(author.id);
  return (
    <AuthorCard author={author}>
      {(anchor) => (
        <Link
          href={href}
          onNavigate={(event) => openProfile(event, href)}
          prefetch={false}
          aria-keyshortcuts="ArrowDown"
          {...props}
          {...anchor}
        >
          {children}
        </Link>
      )}
    </AuthorCard>
  );
}

// An inline label may already live inside a quote or reply link. Do not
// insert nested interactive elements or change its click destination.
export function AuthorHover({ author, as: Tag = "span", children, className }) {
  return (
    <AuthorCard author={author}>
      {({ ref, onPointerEnter, onPointerLeave, onPointerCancel }) => (
        <Tag
          ref={ref}
          className={className}
          onPointerEnter={onPointerEnter}
          onPointerLeave={onPointerLeave}
          onPointerCancel={onPointerCancel}
        >
          {children}
        </Tag>
      )}
    </AuthorCard>
  );
}
