"use client";

import { useLayoutEffect, useRef } from "react";
import { AuthorName, Avatar } from "./Shared";
import { safeSite } from "./profile-bio.mjs";
import { iconButton } from "./styles";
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

const countFormat = new Intl.NumberFormat("zh-CN", {
  notation: "compact",
  maximumFractionDigits: 1,
});

function birthdayLabel(value) {
  if (!value) return "";
  return [
    value.year && value.year + "年",
    value.month && value.month + "月",
    value.day && value.day + "日",
  ]
    .filter(Boolean)
    .join("");
}

export function publicProfile(author) {
  const handle = author.handle;
  if (!/^[a-z0-9_]{1,15}$/i.test(handle || "")) return;
  const site = safeSite({ url: author.profile?.url });
  if (
    site &&
    /^https:\/\/(?:www\.)?(?:x|twitter)\.com\//i.test(site.href) &&
    new URL(site.href).pathname.toLowerCase() === "/" + handle.toLowerCase()
  )
    return site.href;
  return "https://x.com/" + handle;
}

export function ProfileAbout({ author, close, region }) {
  const dialog = useRef(null);
  useLayoutEffect(() => {
    const el = dialog.current;
    const anchor = region.current;
    if (!anchor) return;
    const place = () => {
      const box = anchor.getBoundingClientRect();
      el.style.left = box.left + "px";
      el.style.width = box.width + "px";
    };
    place();
    if (!el.open) el.showModal();
    const observer = new ResizeObserver(place);
    observer.observe(anchor);
    window.addEventListener("resize", place);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", place);
      el.close();
    };
  }, [region]);
  const facts = author.profile || {};
  const about = facts.about_account;
  const changes = about?.username_changes;
  const lastChange = month(changes?.last_changed_at);
  const verification = facts.verification;
  const verified = month(verification?.verified_at);
  const verifiedType = {
    organization: "组织认证",
    government: "政府机构认证",
    individual: "个人认证",
  }[verification?.type];
  const site = safeSite(facts.website);
  const profileUrl = publicProfile(author);
  const rows = [
    ["calendar-days", "加入日期", month(facts.joined)],
    [
      "map-pin",
      "账号所在地",
      about?.based_in,
      about?.location_accurate === false ? "所在地可能不准确" : null,
    ],
    [
      "badge-check",
      verification?.verified ? "已认证" : "未认证",
      verification?.verified
        ? verified
          ? "自 " + verified
          : verifiedType || "是"
        : verification?.verified === false
          ? "否"
          : null,
      [
        verified && verifiedType,
        verification?.verified_by && "认证方 " + verification.verified_by,
      ]
        .filter(Boolean)
        .join(" · "),
    ],
    [
      "at-sign",
      Number.isInteger(changes?.count) && changes.count + " 次用户名更改",
      lastChange ? "上次更改时间 " + lastChange : null,
    ],
    ["globe", "连接自", about?.source],
    [
      "shield-check",
      "身份验证",
      typeof verification?.identity_verified === "boolean"
        ? verification.identity_verified
          ? "已验证"
          : "未验证"
        : null,
    ],
    [
      "map-pinned",
      "注册国家或地区",
      typeof about?.created_country_accurate === "boolean"
        ? about.created_country_accurate
          ? "信息准确"
          : "信息可能不准确"
        : null,
    ],
  ];
  const additional = [
    ["user-round", "用户 ID", author.id],
    [
      "lock-keyhole",
      "帖子可见性",
      typeof author.protected === "boolean"
        ? author.protected
          ? "受保护"
          : "公开"
        : null,
    ],
    ["briefcase-business", "职业", facts.profession],
    ["map-pin", "个人资料位置", facts.location],
    ["cake", "生日", birthdayLabel(facts.birthday)],
    [
      "link",
      "网站",
      site && (
        <a
          className="text-link hover:underline"
          href={site.href}
          rel="noopener noreferrer"
          target="_blank"
        >
          {site.label}
        </a>
      ),
    ],
    ["messages-square", "帖子", facts.statuses],
    ["images", "媒体", facts.media_count],
    ["heart", "喜欢", facts.likes],
    [
      "code",
      "资料嵌入",
      typeof facts.profile_embed === "boolean"
        ? facts.profile_embed
          ? "是"
          : "否"
        : null,
    ],
  ];
  return (
    <dialog
      ref={dialog}
      aria-label="关于此账号"
      onCancel={(e) => {
        e.preventDefault();
        close();
      }}
      onClick={(e) => {
        if (
          e.target === dialog.current &&
          (e.clientX < dialog.current.getBoundingClientRect().left ||
            e.clientX > dialog.current.getBoundingClientRect().right)
        )
          close();
      }}
      className="profile-about fixed inset-y-0 right-auto m-0 h-dvh max-h-none max-w-none overflow-y-auto overscroll-contain bg-canvas pb-[max(20px,env(safe-area-inset-bottom))] text-content backdrop:bg-transparent"
    >
      <header className="sticky top-0 z-10 flex min-h-[calc(53px+env(safe-area-inset-top))] items-center gap-7 bg-canvas/95 px-2 pt-[env(safe-area-inset-top)] backdrop-blur-md">
        <button
          type="button"
          aria-label="返回作者资料"
          className={iconButton + " text-content"}
          onClick={close}
        >
          <Icon icon="lucide:arrow-left" size={20} />
        </button>
        <h2 className="text-xl font-extrabold">关于此账号</h2>
      </header>
      <div className="flex flex-col items-center px-4 pt-5 pb-8 text-center text-sm leading-5">
        <div className="mb-2 size-16 [&>span]:text-2xl!">
          <Avatar author={author} large />
        </div>
        <b className="max-w-full wrap-anywhere">
          <AuthorName author={author} wrap />
        </b>
        {author.handle && <p className="text-secondary">@{author.handle}</p>}
      </div>
      {[rows, additional].map((group, i) => (
        <dl key={i} className={i ? "mt-3 border-t border-line py-2" : ""}>
          {group.map(([icon, title, value, note]) => {
            if (!title || (!value && value !== 0 && icon !== "at-sign"))
              return null;
            return (
              <div
                key={title}
                className={
                  "grid grid-cols-[24px_1fr] items-center gap-x-4 px-4 py-3 text-[15px] leading-5 wrap-anywhere " +
                  (i ? "min-h-[68px]" : "min-h-[84px]")
                }
              >
                <dt className="contents">
                  <span className="row-span-2 grid place-items-center">
                    <Icon icon={"lucide:" + icon} size={20} />
                  </span>
                  <span
                    className={
                      "self-end font-medium " +
                      (!value && value !== 0 ? "row-span-2 self-center!" : "")
                    }
                  >
                    {title}
                  </span>
                </dt>
                {value || value === 0 ? (
                  <dd className="col-start-2 self-start text-secondary">
                    {typeof value === "number"
                      ? value.toLocaleString("zh-CN")
                      : value}
                    {note && <span className="block text-[13px]">{note}</span>}
                  </dd>
                ) : null}
              </div>
            );
          })}
        </dl>
      ))}
      {profileUrl && (
        <a
          className="mx-4 inline-flex min-h-11 items-center gap-2 text-link hover:underline"
          target="_blank"
          rel="noopener noreferrer"
          href={profileUrl}
        >
          在 X 上查看
          <Icon icon="lucide:external-link" size={16} />
        </a>
      )}
    </dialog>
  );
}

export default function ProfileFacts({ author, compact = false, onAbout }) {
  const facts = author.profile;
  if (!facts) return null;
  const joined = month(facts.joined);
  const site = safeSite(facts.website);
  const birth = birthdayLabel(facts.birthday);
  const location = facts.location || facts.about_account?.based_in;
  const counts = [
    [facts.following, "正在关注"],
    [facts.followers, "关注者"],
  ].filter(([n]) => Number.isSafeInteger(n));
  return (
    <>
      {!compact && (
        <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-1 text-[15px] leading-5 text-secondary [&>*]:inline-flex [&>*]:min-w-0 [&>*]:items-center [&>*]:gap-1 wrap-anywhere">
          {facts.profession && (
            <span>
              <Icon icon="lucide:briefcase-business" size={17} />
              {facts.profession}
            </span>
          )}
          {location && (
            <span title={facts.location ? "个人资料位置" : "账号所在地"}>
              <Icon icon="lucide:map-pin" size={17} />
              {location}
              {!facts.location &&
              facts.about_account?.location_accurate === false
                ? "（可能不准确）"
                : ""}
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
          {birth && (
            <span>
              <Icon icon="lucide:cake" size={17} />
              {birth}出生
            </span>
          )}
          <button
            type="button"
            aria-haspopup="dialog"
            title="关于此账号"
            className="hover:underline"
            onClick={onAbout}
          >
            <Icon icon="lucide:calendar-days" size={17} />
            {joined ? joined + " 加入" : "关于此账号"}
            <Icon icon="lucide:chevron-right" size={15} />
          </button>
        </div>
      )}
      {counts.length > 0 && (
        <div className="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-sm leading-5 text-secondary tabular-nums">
          {counts.map(([n, label]) => (
            <span key={label} title={n.toLocaleString("zh-CN") + " " + label}>
              <b className="text-content">{countFormat.format(n)}</b> {label}
            </span>
          ))}
        </div>
      )}
    </>
  );
}
