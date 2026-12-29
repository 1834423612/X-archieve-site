"use client";

import { useEffect, useState } from "react";
import { AuthorLink } from "./AuthorCard";
import { localMedia, mutate, useResource } from "./client";
import { useSession } from "./SessionGate";
import { field } from "./styles";

const colors = ["#385675", "#825239", "#17675b", "#654788", "#8e3d62"];

export function AccountAvatar({ account, small, linked, onNavigate }) {
  const profile = account.xProfile;
  const src = localMedia(profile?.avatar);
  const [broken, setBroken] = useState(null);
  const avatar = (
    <span
      className={
        "grid shrink-0 place-items-center overflow-hidden rounded-full font-bold uppercase text-white " +
        (small ? "size-7 text-sm" : "size-10 text-lg")
      }
      style={{ background: colors[account.id % colors.length] }}
      aria-hidden
    >
      {src && src !== broken ? (
        <img
          key={src}
          src={src}
          loading="lazy"
          decoding="async"
          alt=""
          className="size-full object-cover"
          onError={() => setBroken(src)}
        />
      ) : (
        account.username[0]
      )}
    </span>
  );
  // Menu buttons and parked accounts must never gain a nested profile link.
  if (!linked || profile?.source !== "binding" || !profile.uid) return avatar;
  return (
    <AuthorLink
      author={{ ...profile, id: profile.uid }}
      aria-label={"查看 @" + profile.handle + " 的归档"}
      className="pointer-events-auto block shrink-0 rounded-full hover:opacity-85"
      onNavigate={onNavigate}
    >
      {avatar}
    </AuthorLink>
  );
}

export function AccountName({ account }) {
  const name = account.xProfile?.name?.trim();
  return (
    <span
      className="inline-flex max-w-full items-baseline align-top"
      title={name ? account.username + "（" + name + "）" : account.username}
    >
      <span className="min-w-0 truncate">{account.username}</span>
      {name && (
        <span className="inline-flex min-w-0 shrink-[2] text-[14px] font-normal">
          （<bdi className="truncate">{name}</bdi>）
        </span>
      )}
    </span>
  );
}

export function AccountLabel({ account, rail, pending = 0, accountCount = 1 }) {
  return (
    <span
      className={"min-w-0 flex-1 text-left " + (rail ? "hidden xl:block" : "")}
    >
      <strong className="block truncate text-[15px]">
        <AccountName account={account} />
      </strong>
      <span className="block text-sm text-secondary">
        {account.role === "admin" ? "管理员" : "普通用户"}
        {accountCount > 1 && (
          <> · <span className="whitespace-nowrap">{accountCount} 个账号</span></>
        )}
        {pending > 0 && (
          <span className="ml-2 text-[13px] font-semibold text-link">
            {pending} 项待审批
          </span>
        )}
      </span>
    </span>
  );
}

export function ProfilePreferences({ version }) {
  const { user, setXProfile } = useSession();
  const [revision, reload] = useState(0);
  const { data, error } = useResource("/auth/profile", [version, revision]);
  const [profile, setProfile] = useState(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  useEffect(() => {
    if (Array.isArray(data?.profiles)) {
      setProfile(data);
      setXProfile(data.xProfile);
    }
  }, [data, setXProfile]);

  async function save(fields) {
    setBusy(true);
    setMessage("");
    try {
      const result = await mutate("/auth/profile", "PATCH", fields);
      setProfile(result);
      setXProfile(result.xProfile);
    } catch (e) {
      setMessage(
        e instanceof TypeError ? "未能保存，请检查网络后重试。" : e.message,
      );
    } finally {
      setBusy(false);
    }
  }

  if (error && (user.xProfile || profile || version))
    return (
      <p className="mb-3 text-sm text-secondary" role="alert">
        无法读取 X 账号设置。
        <button className="text-link" onClick={() => reload((n) => n + 1)}>
          重试
        </button>
      </p>
    );
  if (!profile?.profiles.length) return null;
  const { xProfile, profiles, selectedUid, showAvatar } = profile;
  return (
    <section
      className="mb-3 space-y-3 border-t border-line pt-4 pb-2 text-[15px]"
      aria-label="X 资料显示"
    >
      <div className="flex items-center justify-between gap-3">
        <span className="font-medium">同步的 X 账号</span>
        {xProfile && (
          <button
            type="button"
            className="min-h-9 text-sm text-danger hover:underline disabled:opacity-60"
            disabled={busy}
            onClick={() => save({ unlink: true })}
          >
            解绑 X 账号
          </button>
        )}
      </div>
      <select
        aria-label="同步的 X 账号"
        className={field + " w-full min-w-0 truncate font-normal"}
        value={xProfile ? (selectedUid ?? "") : "unlinked"}
        disabled={busy}
        onChange={(event) => save({ selectedUid: event.target.value || null })}
      >
        {!xProfile && (
          <option value="unlinked" disabled>
            未绑定
          </option>
        )}
        <option value="">自动（最近关联）</option>
        {profiles.map((item) => (
          <option key={item.uid} value={item.uid}>
            {item.name} · @{item.handle}
            {item.source === "import" ? "（私人导入）" : ""}
          </option>
        ))}
      </select>
      <p className="text-[13px] leading-5 text-secondary">
        {xProfile
          ? "当前使用 @" +
            xProfile.handle +
            "。解绑或切换会保留所有 X 资料和归档。"
          : "选择已保存的账号即可重新绑定，归档和导入记录均已保留。"}
      </p>
      {xProfile && (
        <button
          type="button"
          role="switch"
          aria-label="显示 X 头像"
          aria-checked={showAvatar}
          disabled={busy}
          onClick={() => save({ showAvatar: !showAvatar })}
          className="flex min-h-11 w-full items-center justify-between gap-4 text-left disabled:opacity-60"
        >
          <span>
            <span className="block font-medium">显示 X 头像</span>
            <span className="mt-1 block text-[13px] leading-5 text-secondary">
              {showAvatar
                ? xProfile.avatar
                  ? "使用 @" + xProfile.handle + " 的归档头像。"
                  : "@" +
                    xProfile.handle +
                    " 暂无可用头像，先显示用户名首字母。"
                : "已隐藏头像，仍会在用户名旁显示 X 昵称。"}
            </span>
          </span>
          <span
            aria-hidden
            className={
              "flex h-5 w-[34px] shrink-0 items-center rounded-full p-0.5 transition-colors " +
              (showAvatar ? "bg-accent" : "bg-secondary")
            }
          >
            <span
              className={
                "size-4 rounded-full bg-white transition-transform " +
                (showAvatar ? "translate-x-[14px]" : "")
              }
            />
          </span>
        </button>
      )}
      {message && (
        <p role="alert" className="text-sm text-danger">
          {message}
        </p>
      )}
    </section>
  );
}
