"use client";

import { useState } from "react";
import { ArchiveDialog } from "./ArchiveDialog";
import Icon from "./Icon";

const monthFormat = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric",
  month: "long",
  timeZone: "UTC",
});
function month(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isFinite(+date) ? monthFormat.format(date) : null;
}

export function VerifiedBadge({ author }) {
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
      className="ms-1 inline-block size-[1.16em] shrink-0 align-[-.18em]"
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

function safeSite(site) {
  try {
    const url = new URL(site?.url);
    if (
      ["https:", "http:"].includes(url.protocol) &&
      !url.username &&
      !url.password
    )
      return { href: url.href, label: site.display_url || url.hostname };
  } catch {
    /* Partial source record. */
  }
}

export default function ProfileFacts({ author, compact = false }) {
  const [open, setOpen] = useState(false);
  const facts = author.profile;
  if (!facts) return null;
  const about = facts.about_account;
  const joined = month(facts.joined);
  const verified = month(facts.verification?.verified_at);
  const site = safeSite(facts.website);
  const changes = about?.username_changes;
  const lastChange = month(changes?.last_changed_at);
  const details = [
    ["calendar-days", "加入日期", joined],
    [
      "map-pin",
      "账号所在地",
      about?.based_in &&
        about.based_in +
          (about.location_accurate === false ? "（可能不准确）" : ""),
    ],
    [
      "badge-check",
      "已认证",
      facts.verification?.verified && verified && "自 " + verified,
    ],
    [
      "at-sign",
      "用户名更改",
      Number.isInteger(changes?.count) &&
        changes.count +
          " 次" +
          (lastChange ? " · 上次更改时间 " + lastChange : ""),
    ],
    ["globe", "连接自", about?.source],
    ["messages-square", "帖子", facts.statuses],
    ["images", "媒体", facts.media_count],
    ["heart", "喜欢", facts.likes],
  ].filter(([, , value]) => value || value === 0);
  const counts = [
    [facts.following, "正在关注"],
    [facts.followers, "关注者"],
  ].filter(([count]) => Number.isSafeInteger(count));
  return (
    <>
      {!compact &&
        (site || facts.profession || facts.location || details.length > 0) && (
          <div className="mt-3 flex flex-wrap gap-x-3 gap-y-1 text-secondary [&>*]:inline-flex [&>*]:min-w-0 [&>*]:items-center [&>*]:gap-1 wrap-anywhere">
            {facts.profession && (
              <span>
                <Icon icon="lucide:briefcase-business" size={17} />
                {facts.profession}
              </span>
            )}
            {facts.location && (
              <span>
                <Icon icon="lucide:map-pin" size={17} />
                {facts.location}
              </span>
            )}
            {site && (
              <a
                className="text-link hover:underline"
                href={site.href}
                rel="noopener noreferrer"
                target="_blank"
              >
                <Icon
                  icon="lucide:link"
                  className="shrink-0 text-secondary"
                  size={17}
                />
                {site.label}
              </a>
            )}
            {details.length > 0 && (
              <button
                type="button"
                aria-haspopup="dialog"
                className="hover:underline"
                onClick={() => setOpen(true)}
              >
                <Icon icon="lucide:calendar-days" size={17} />
                {joined ? joined + " 加入" : "关于此账号"}
                <Icon icon="lucide:chevron-right" size={15} />
              </button>
            )}
          </div>
        )}
      {counts.length > 0 && (
        <div className="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-sm text-secondary tabular-nums">
          {counts.map(([count, label]) => (
            <span key={label}>
              <b className="text-content">{count.toLocaleString("zh-CN")}</b>{" "}
              {label}
            </span>
          ))}
        </div>
      )}
      {open && (
        <ArchiveDialog name="关于此账号" close={() => setOpen(false)}>
          <div className="mb-4 text-center">
            <b>
              {author.name}
              <VerifiedBadge author={author} />
            </b>
            {author.handle && (
              <p className="text-secondary">@{author.handle}</p>
            )}
          </div>
          <dl>
            {details.map(([icon, label, value]) => (
              <div
                key={label}
                className="grid grid-cols-[24px_1fr] gap-x-3 py-4 wrap-anywhere"
              >
                <span className="row-span-2 self-center">
                  <Icon icon={"lucide:" + icon} />
                </span>
                <dt>{label}</dt>
                <dd className="text-secondary">{value}</dd>
              </div>
            ))}
          </dl>
        </ArchiveDialog>
      )}
    </>
  );
}
