"use client";

import Link from "next/link";
import { useLayoutEffect, useRef, useState } from "react";
import { AccountAvatar, AccountName, ProfilePreferences } from "./AccountIdentity";
import { OtherAccounts } from "./AccountSwitcher";
import Icon from "./Icon";
import { mutate } from "./client";
import { useSession } from "./SessionGate";
import { button, iconButton, field, primary } from "./styles";

const sections = [
  [
    "account",
    "账号",
    "user-round",
    "账号信息 用户名 头像 昵称 退出登录 绑定 导入 归档作者 我的抓取",
  ],
  ["access", "安全和访问", "lock-keyhole", "更改密码 登录 权限 隐私"],
  [
    "appearance",
    "外观",
    "sliders-horizontal",
    "字体尺寸 颜色 背景 主题 浅色 深色",
  ],
  ["video", "视频播放", "circle-play", "自动播放 静音 循环 双击"],
  ["about", "关于备份站", "info", "快捷键 许可 隐私"],
];
const colors = [
  ["blue", "蓝色", "#1d9bf0"],
  ["gold", "黄色", "#f5bf28"],
  ["pink", "粉色", "#e6347a"],
  ["purple", "紫色", "#7652ff"],
  ["orange", "橙色", "#fa7a29"],
  ["green", "绿色", "#35b47a"],
];
const muted = "text-[13px] leading-5 text-secondary";
const group = "space-y-4 border-t border-line py-6";
function save(key, value) {
  document.documentElement.dataset[key] = value;
  document.cookie =
    "archive_" +
    key +
    "=" +
    value +
    "; Path=/; Max-Age=31536000; SameSite=Strict";
}

function Appearance({ user }) {
  const root = document.documentElement;
  const [size, setSize] = useState(Number(root.dataset.size || 3));
  const [accent, setAccent] = useState(root.dataset.accent || "blue");
  const [theme, setTheme] = useState(root.dataset.theme || "light");
  return (
    <>
      <p className={muted}>外观设置保存在当前浏览器，切换账号后仍然生效。</p>
      <article className="my-5 flex items-start gap-3 rounded-2xl border border-outline p-4">
        <AccountAvatar account={user} />
        <div className="min-w-0">
          <b className="block truncate">
            <AccountName account={user} />{" "}
            <span className="font-normal text-secondary">· 刚刚</span>
          </b>
          <p className="text-[length:calc(15px+var(--reading-adjust,0px))] leading-snug">
            在备份站阅读保存的帖子、图片和视频。试试新的字号和
            <span className="text-link">链接颜色</span>。
          </p>
        </div>
      </article>
      <section className={group}>
        <label htmlFor="reading-size" className={muted + " font-semibold"}>
          帖子字体尺寸
        </label>
        <div className="flex items-center gap-4 py-2">
          <span className="text-xs">
            Aa
            <br />啊
          </span>
          <div className="relative flex min-w-0 flex-1 items-center">
            <div
              aria-hidden
              className="pointer-events-none absolute inset-x-2 flex h-0.5 items-center justify-between bg-accent/30"
            >
              <span
                className="absolute left-0 h-full bg-accent"
                style={{ width: (size - 1) * 25 + "%" }}
              />
              {[1, 2, 3, 4, 5].map((n) => (
                <span
                  key={n}
                  className={
                    "-mx-1 size-2 rounded-full " +
                    (n <= size ? "bg-accent" : "bg-accent/30")
                  }
                />
              ))}
            </div>
            <input
              id="reading-size"
              type="range"
              min={1}
              max={5}
              step={1}
              value={size}
              aria-valuetext={["小", "偏小", "标准", "偏大", "大"][size - 1]}
              onChange={(e) => {
                setSize(+e.target.value);
                save("size", e.target.value);
              }}
              className="relative h-10 w-full min-w-0 cursor-pointer appearance-none rounded-full bg-transparent accent-accent [&::-webkit-slider-thumb]:size-4 [&::-webkit-slider-thumb]:appearance-none [&::-webkit-slider-thumb]:rounded-full [&::-webkit-slider-thumb]:bg-accent [&::-webkit-slider-thumb]:shadow-lg"
            />
          </div>
          <span className="text-xl">
            Aa
            <br />啊
          </span>
        </div>
      </section>
      <section className={group}>
        <h4 className={muted + " font-semibold"}>颜色</h4>
        <div className="-ml-2 flex flex-wrap">
          {colors.map(([key, name, value]) => (
            <button
              key={key}
              aria-label={name}
              title={name}
              aria-pressed={key === accent}
              className="group grid size-10 place-items-center rounded-full hover:bg-surface"
              onClick={() => {
                setAccent(key);
                save("accent", key);
              }}
            >
              <span
                className="size-6 rounded-full group-aria-pressed:ring-2 group-aria-pressed:ring-offset-2 group-aria-pressed:ring-offset-canvas"
                style={{ backgroundColor: value, color: value }}
              />
            </button>
          ))}
        </div>
      </section>
      <section className={group}>
        <h4 className={muted + " font-semibold"}>背景</h4>
        {[
          ["light", "经典浅色"],
          ["dark", "经典深色"],
        ].map(([key, name]) => (
          <button
            key={key}
            className="group flex min-h-10 w-full items-center justify-between text-left font-medium"
            aria-pressed={theme === key}
            onClick={() => {
              setTheme(key);
              save("theme", key);
            }}
          >
            {name}
            <span className="size-5 rounded-full border-2 border-secondary group-aria-pressed:border-[6px] group-aria-pressed:border-accent" />
          </button>
        ))}
      </section>
    </>
  );
}

function VideoSettings() {
  const [autoplay, setAutoplay] = useState(
    document.documentElement.dataset.autoplay !== "0",
  );
  return (
    <>
      <label className="flex min-h-12 cursor-pointer items-center justify-between gap-3">
        <b className="font-medium">静音自动播放视频</b>
        <input
          type="checkbox"
          role="switch"
          aria-label="静音自动播放视频"
          checked={autoplay}
          className="relative h-5 w-9 shrink-0 cursor-pointer appearance-none rounded-full bg-secondary transition-colors after:absolute after:top-0.5 after:left-0.5 after:size-4 after:rounded-full after:bg-white after:transition-transform checked:bg-accent checked:after:translate-x-4"
          onChange={(e) => {
            setAutoplay(e.target.checked);
            save("autoplay", e.target.checked ? "1" : "0");
          }}
        />
      </label>
      <p className={muted + " mb-6"}>
        默认静音循环播放画面中最完整的一段视频。系统开启「减少动态效果」时需手动播放。
      </p>
      <section className={group}>
        <h4 className="font-medium">全屏播放</h4>
        <p className={muted}>
          点按视频即可隐藏或显示控件。双击左右两侧可快退或快进，间隔可在播放器的菜单中修改。
        </p>
      </section>
    </>
  );
}

function Password() {
  const { signedOut } = useSession();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function submit(e) {
    e.preventDefault();
    if (busy) return;
    const values = new FormData(e.currentTarget);
    if (values.get("newPassword") !== values.get("confirm"))
      return setError("两次输入的新密码不一致。");
    setBusy(true);
    setError("");
    try {
      await mutate("/auth/password", "POST", {
        currentPassword: values.get("currentPassword"),
        newPassword: values.get("newPassword"),
      });
      signedOut();
    } catch (err) {
      setError(err.message);
      setBusy(false);
    }
  }
  return (
    <form onSubmit={submit} className="space-y-4">
      <p className={muted}>
        请使用 12 到 128 个字符。保存后，所有设备都需要重新登录备份站。
      </p>
      {[
        ["currentPassword", "当前密码"],
        ["newPassword", "新密码"],
        ["confirm", "确认新密码"],
      ].map(([key, label]) => (
        <label key={key} className="block text-sm font-medium">
          {label}
          <input
            type="password"
            required
            minLength={12}
            maxLength={128}
            name={key}
            autoComplete={
              key === "currentPassword" ? "current-password" : "new-password"
            }
            className={field}
          />
        </label>
      ))}
      {error && (
        <p role="alert" className="text-sm text-danger">
          {error}
        </p>
      )}
      <button className={primary} disabled={busy}>
        保存新密码
      </button>
    </form>
  );
}

function Row({ label, icon, note, href, onClick }) {
  const Tag = href ? Link : "button";
  return (
    <Tag
      {...(href ? { href, prefetch: false } : { type: "button" })}
      onClick={onClick}
      className="-mx-2 flex min-h-14 w-[calc(100%+16px)] items-center gap-4 rounded-xl p-2 text-left transition-colors hover:bg-hover"
    >
      <Icon icon={"lucide:" + icon} size={19} />
      <span className="min-w-0 flex-1">
        <span className="block font-medium">{label}</span>
        {note && (
          <span className={muted + " mt-1 block wrap-anywhere"}>{note}</span>
        )}
      </span>
      <Icon
        icon="lucide:chevron-right"
        size={17}
        className="shrink-0 text-secondary"
      />
    </Tag>
  );
}

const grants = [
  ["canCaptureAccount", "抓取账号"],
  ["canCapturePost", "抓取帖子"],
  ["canDeletePost", "删除帖子"],
  ["canDeleteMedia", "删除媒体"],
  ["canViewProtected", "查看受保护归档"],
];
function Account({ close, show }) {
  const { user, admin, logout } = useSession();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  return (
    <>
      <div className="mb-4 flex items-center gap-3">
        <AccountAvatar account={user} linked onNavigate={close} />
        <div className="min-w-0 grow">
          <strong className="block truncate"><AccountName account={user} /></strong>
          <p className={muted}>{admin ? "管理员" : "普通用户"}</p>
        </div>
        <button
          className={button + " shrink-0"}
          disabled={busy}
          onClick={async () => {
            setBusy(true);
            try {
              await logout();
            } catch {
              setBusy(false);
              setError("退出尚未确认，请检查连接后重试。");
            }
          }}
        >
          退出登录
        </button>
      </div>
      {error && (
        <p role="alert" className="text-sm text-danger">
          {error}
        </p>
      )}
      <ProfilePreferences />
      <OtherAccounts />
      <Row
        label="账号信息"
        icon="user-round"
        note="查看站点账号和已开通的权限。"
        onClick={() => show("profile")}
      />
      <Row
        label="更改密码"
        icon="key-round"
        note="为备份站账号设置新密码。"
        onClick={() => show("password")}
      />
      <Row
        label="X 绑定与导入"
        icon="folder-input"
        note="导入个人数据或申请绑定自己的 X 账号。"
        href="/account-import"
        onClick={close}
      />
      <nav aria-label="归档工具" className="mt-5 border-t border-line pt-3">
        <Row label="归档作者" icon="users" href="/authors" onClick={close} />
        <Row
          label={admin ? "抓取管理" : "我的抓取"}
          icon="cloud-download"
          href="/crawl"
          onClick={close}
        />
        {admin && (
          <>
            <Row
              label="用户管理"
              icon="users-round"
              href="/users"
              onClick={close}
            />
            <Row
              label="管理归档"
              icon="database"
              href="/manage"
              onClick={close}
            />
          </>
        )}
      </nav>
    </>
  );
}

export default function Settings({ close, initialPage }) {
  const { user, admin, capture } = useSession();
  const [filter, search] = useState("");
  const preference = "archive.ui.settings." + user.id;
  const [category, select] = useState(() => {
    try {
      const initial = initialPage || sessionStorage.getItem(preference);
      if (sections.some(([key]) => key === initial)) return initial;
    } catch {
      /* Browsers can disable storage. */
    }
    return "account";
  });
  useLayoutEffect(() => {
    try {
      sessionStorage.setItem(preference, category);
    } catch {
      /* Session only. */
    }
  }, [category, preference]);
  const [detail, show] = useState("");
  const dialog = useRef(null);
  const pane = useRef(null);
  useLayoutEffect(() => {
    const el = dialog.current;
    if (!el.open) el.showModal();
  }, []);
  useLayoutEffect(() => {
    pane.current.scrollTop = 0;
  }, [category, detail]);
  const title = sections.find(([key]) => key === category)[1];
  const options = sections.filter(([, label, , keywords]) =>
    (label + keywords).includes(filter.trim()),
  );
  return (
    <dialog
      aria-label="设置"
      ref={dialog}
      onCancel={close}
      onClick={(event) => {
        if (event.target !== dialog.current) return;
        const r = dialog.current.getBoundingClientRect();
        if (
          event.clientX < r.left ||
          event.clientX > r.right ||
          event.clientY < r.top ||
          event.clientY > r.bottom
        )
          close();
      }}
      className="fixed inset-0 m-auto h-[min(82dvh,680px)] max-h-none w-[min(96vw,960px)] max-w-none overflow-hidden rounded-2xl border border-content/15 bg-canvas text-content shadow-[0_12px_44px_#0002] backdrop:bg-black/20 max-md:h-dvh max-md:w-full max-md:rounded-none max-md:border-none"
    >
      <div className="flex h-full min-w-0 flex-col md:flex-row">
        {/* Give showModal a non-editable initial focus target. Blurring the
            first input after opening is too late to prevent a mobile IME. */}
        <nav
          tabIndex={-1}
          aria-label="设置分类"
          className="flex min-h-0 shrink-0 flex-col border-b border-line focus-visible:outline-none md:w-[min(31%,280px)] md:border-r md:border-b-0"
        >
          <div className="flex items-center gap-2 p-3 md:p-4">
            <label className="flex min-w-0 grow items-center gap-2 rounded-full bg-content/[.045] px-3 text-secondary focus-within:ring-1 focus-within:ring-accent">
              <Icon icon="lucide:search" size={17} />
              <input
                aria-label="搜索设置"
                type="search"
                autoComplete="off"
                className="h-10 min-w-0 flex-1 bg-transparent text-sm text-content outline-none focus-visible:outline-none"
                placeholder="搜索设置"
                value={filter}
                onChange={(e) => search(e.target.value)}
                onKeyDown={(e) => {
                  if (
                    e.key === "Enter" &&
                    options.length &&
                    !e.nativeEvent.isComposing
                  ) {
                    select(options[0][0]);
                    show("");
                    search("");
                  }
                }}
              />
            </label>
            <button
              aria-label="关闭设置"
              className={iconButton + " md:hidden"}
              onClick={close}
            >
              <Icon icon="lucide:x" />
            </button>
          </div>
          <div className="flex shrink-0 gap-1 overflow-x-auto overscroll-contain px-3 pb-2 md:shrink md:flex-col md:overflow-y-auto md:pb-5">
            {options.map(([key, label, icon]) => (
              <button
                key={key}
                aria-pressed={category === key}
                aria-label={label}
                className="flex min-h-10 shrink-0 items-center gap-2 rounded-xl px-3 text-sm font-medium transition-colors hover:bg-hover aria-pressed:bg-content/[.065] md:min-h-11 md:gap-4 md:text-[15px]"
                onClick={() => {
                  select(key);
                  show("");
                  search("");
                }}
              >
                <Icon icon={"lucide:" + icon} size={19} />
                {label}
                {key === "account" && (
                  <span className="ml-auto hidden min-w-0 flex-1 truncate text-right text-sm font-normal text-secondary lg:block">
                    @{user.username}
                  </span>
                )}
              </button>
            ))}
            {!options.length && (
              <p className={muted + " px-3 py-2"}>没有找到相关设置</p>
            )}
          </div>
        </nav>
        <div className="flex min-h-0 min-w-0 flex-1 flex-col">
          <div className="relative flex min-h-12 shrink-0 items-center justify-center px-14 md:min-h-[72px]">
            {detail && (
              <button
                aria-label="返回上一级"
                className={iconButton + " absolute left-3"}
                onClick={() => show("")}
              >
                <Icon icon="lucide:chevron-left" />
              </button>
            )}
            <h2 className="text-[17px] font-bold">
              {{ profile: "账号信息", password: "更改密码" }[detail] || title}
            </h2>
            <button
              aria-label="关闭设置"
              className={iconButton + " absolute right-4 max-md:hidden"}
              onClick={close}
            >
              <Icon icon="lucide:x" />
            </button>
          </div>
          <div
            ref={pane}
            key={detail || category}
            className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-4 pt-2 pb-[max(24px,env(safe-area-inset-bottom))] md:px-6 md:pt-4"
          >
            {detail === "profile" ? (
              <dl className="divide-y divide-line">
                {[
                  [user.username, "用户名"],
                  [admin ? "管理员" : "普通用户", "角色"],
                  ...grants.map(([key, label]) => [
                    admin || user[key] ? "已开通" : "未开通",
                    label,
                  ]),
                ].map(([value, label]) => (
                  <div className="space-y-1 py-3" key={label}>
                    <dt className="font-medium">{label}</dt>
                    <dd className={muted + " wrap-anywhere"}>{value}</dd>
                  </div>
                ))}
              </dl>
            ) : detail === "password" ? (
              <Password />
            ) : category === "account" ? (
              <Account close={close} show={show} />
            ) : category === "appearance" ? (
              <Appearance user={user} />
            ) : category === "video" ? (
              <VideoSettings />
            ) : category === "access" ? (
              <>
                <Row
                  label="更改密码"
                  note="更改后需要在所有设备上重新登录。"
                  icon="key-round"
                  onClick={() => show("password")}
                />
                <Row
                  label="我的权限"
                  icon="shield-check"
                  note="查看账号可以使用的功能。"
                  onClick={() => show("profile")}
                />
                <section className={group + " mt-6"}>
                  <b>数据可见范围</b>
                  <p className={muted}>
                    管理员可管理共享抓取池。普通用户只可阅读已关联的归档，受保护内容需要另行授权。在「X
                    绑定与导入」上传的个人导出记录仅自己可见。
                  </p>
                </section>
              </>
            ) : (
              <>
                <h3 className="text-xl font-bold">备份站</h3>
                <p className="my-4">
                  备份站独立运行。此处的喜欢、书签和关注仅影响本地归档。
                </p>
                <p className={group}>
                  {capture && "按 N 快捷备份，"}按 / 搜索，按 ? 打开设置。
                </p>
                <p className={muted}>
                  部分组件改编自 TweetNook v1.6.0。
                  <a href="/licenses/TweetNook-2.0.txt" className="text-link">
                    Apache 2.0 许可证
                  </a>
                </p>
              </>
            )}
          </div>
        </div>
      </div>
    </dialog>
  );
}
