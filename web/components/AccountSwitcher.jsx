"use client";

import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import Icon from "./Icon";
import { AuthForm, useDeviceAccounts, useSession } from "./SessionGate";
import { button, iconButton } from "./styles";

import { AccountLabel, AccountAvatar } from "./AccountIdentity";
import { useArchiveTransfer } from "./ArchiveTransferProvider";

function Identity({ account }) {
  return (
    <>
      <AccountAvatar account={account} />
      <AccountLabel account={account} />
    </>
  );
}

export function AccountTrigger({ open, placement }) {
  const { user } = useSession();
  const { accounts } = useDeviceAccounts();
  const count = accounts.length + 1;
  const description = "当前账号 @" + user.username + (count > 1 ? "，已登录 " + count + " 个账号" : "");
  const compact = placement === "bottom";
  const rail = placement === "rail";
  return (
    <button
      aria-label="账号菜单"
      aria-haspopup="dialog"
      aria-description={description}
      title={description}
      onClick={(event) => open("switcher", rail ? event.currentTarget : null)}
      className={
        compact
          ? "flex h-full min-w-11 flex-1 items-center justify-center rounded-full active:bg-content/10"
          : "flex w-full shrink-0 items-center gap-3 rounded-full p-2 text-content transition-colors hover:bg-content/[.06] active:bg-content/10 " +
            (rail
              ? "scroll-my-1 justify-center xl:justify-start xl:gap-2 xl:pr-3 xl:pl-1"
              : "min-h-14")
      }
    >
      <span className="relative shrink-0">
        <AccountAvatar account={user} small={compact} />
        {count > 1 && (compact || rail) && (
          <span
            aria-hidden
            className={
              "absolute -top-1 -right-1.5 grid size-4 place-items-center rounded-full bg-link text-[11px] leading-none font-bold text-canvas ring-2 ring-canvas " +
              (rail ? "xl:hidden" : "")
            }
          >
            {count}
          </span>
        )}
      </span>
      {!compact && (
        <>
          <AccountLabel account={user} rail={rail} accountCount={count} />
          <span className={"relative shrink-0 " + (rail ? "hidden xl:block" : "")}>
            <Icon icon="lucide:ellipsis" />
            {count > 1 && (
              <span aria-hidden className="absolute -top-0.5 -right-0.5 size-2 rounded-full bg-accent ring-2 ring-canvas" />
            )}
          </span>
        </>
      )}
    </button>
  );
}

function useAccounts() {
  const { user } = useSession();
  const { accounts, error, load, removeAccount } = useDeviceAccounts();
  useEffect(() => load(), [load]);
  return { user, accounts, error, reload: () => load(true), removeAccount };
}

function ListError({ reload }) {
  return (
    <p className="px-4 py-2 text-sm text-secondary" role="alert">
      无法获取已登录账号。
      <button className="text-link" onClick={reload}>
        重试
      </button>
    </p>
  );
}

export function LogoutButton({ menu = false, disabled = false }) {
  const { user, logout } = useSession();
  const transfer = useArchiveTransfer();
  const dialog = useRef(null);
  const description = useId();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function confirm() {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await logout();
    } catch {
      setBusy(false);
      setError("未能确认退出，请检查网络后重试。");
    }
  }

  return (
    <>
      <button
        type="button"
        aria-haspopup="dialog"
        disabled={disabled}
        className={
          "inline-flex shrink-0 items-center gap-2 rounded-full text-danger hover:bg-danger/5 active:bg-danger/10 " +
          (menu
            ? "min-h-11 max-w-full px-3 text-[15px] font-medium"
            : "min-h-10 border border-danger/30 px-3 text-sm font-bold")
        }
        onClick={(event) => {
          setError("");
          event.currentTarget.focus({ preventScroll: true });
          dialog.current.showModal();
        }}
      >
        <Icon icon="lucide:log-out" size={18} />
        <span className="truncate">退出登录{menu && " @" + user.username}</span>
      </button>
      <dialog
        ref={dialog}
        role="alertdialog"
        aria-label="退出登录"
        aria-describedby={description}
        className="fixed inset-0 m-auto max-h-[90dvh] w-[min(92vw,340px)] max-w-none overflow-y-auto rounded-2xl bg-canvas p-6 text-left text-content shadow-2xl backdrop:bg-black/40"
        onCancel={(event) => {
          // Escape dismisses only this confirmation, not the surrounding menu.
          event.stopPropagation();
          if (busy) event.preventDefault();
        }}
        onClick={(event) => {
          if (busy || event.target !== event.currentTarget) return;
          const rect = event.currentTarget.getBoundingClientRect();
          if (
            event.clientX < rect.left || event.clientX > rect.right ||
            event.clientY < rect.top || event.clientY > rect.bottom
          ) dialog.current.close();
        }}
      >
        <h2 className="text-xl font-bold wrap-anywhere">退出 @{user.username}？</h2>
        <div id={description} className="mt-2 text-[15px] leading-6 text-secondary">
          仅在此浏览器退出当前账号，已保存的归档会保留。
          {transfer?.preview && (
            <p className="mt-2 text-danger">退出会中断当前导入。下次续传需重新选择导出包。</p>
          )}
        </div>
        {error && <p role="alert" className="mt-3 text-sm text-danger">{error}</p>}
        <div className="mt-6 grid grid-cols-2 gap-3 text-[15px] font-bold">
          <button
            type="button"
            disabled={busy}
            className="min-h-11 rounded-full border border-outline hover:bg-surface"
            onClick={() => dialog.current.close()}
          >
            取消
          </button>
          <button
            type="button"
            disabled={busy}
            className="min-h-11 rounded-full bg-danger text-canvas hover:opacity-90 disabled:opacity-60"
            onClick={confirm}
          >
            {busy ? "正在退出…" : "确认退出"}
          </button>
        </div>
      </dialog>
    </>
  );
}

function AccountList({ add, manage, close }) {
  const { switchAccount } = useSession();
  const { user, accounts, error, reload } = useAccounts();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  async function change(action) {
    if (busy) return;
    setBusy(true);
    try {
      await action();
    } catch (e) {
      if (e.code === "account_changed") return;
      setBusy(false);
      setMessage(
        e instanceof TypeError ? "操作未确认，请检查网络后重试。" : e.message,
      );
      reload();
    }
  }
  const action =
    "flex min-h-11 w-full items-center px-4 py-2 text-left text-[15px] font-bold hover:bg-hover active:bg-content/10";
  return (
    <div role="group" aria-label="当前账号" className="min-h-0 overflow-y-auto overscroll-contain py-1.5">
      {[user, ...accounts].map((account) => {
        const current = account.id === user.id;
        return (
          <button
            key={account.id}
            type="button"
            aria-current={current ? "true" : undefined}
            aria-label={
              (current ? "当前账号 @" : "切换到 @") + account.username
            }
            className={action + " min-h-16 gap-3 font-normal"}
            disabled={busy}
            onClick={() =>
              current ? close() : change(() => switchAccount(account.id))
            }
          >
            <Identity account={account} />
            {current && (
              <span aria-hidden className="grid size-4 shrink-0 place-items-center rounded-full bg-[#39b878] text-white">
                <Icon icon="lucide:check" size={12} strokeWidth={3.2} />
              </span>
            )}
          </button>
        );
      })}
      {error && <ListError reload={reload} />}
      <hr className="mx-3 my-1 border-line" />
      {accounts.length < 4 && (
        <button className={action} onClick={add} disabled={busy}>
          添加已有账号
        </button>
      )}
      <button className={action} onClick={manage} disabled={busy}>
        管理账号
      </button>
      <div className="mx-3 mt-1 border-t border-line pt-1">
        <LogoutButton menu disabled={busy} />
      </div>
      {message && (
        <p role="alert" className="px-4 py-2 text-sm text-danger">
          {message}
        </p>
      )}
    </div>
  );
}

export function AccountSwitcher({ anchor, close, open }) {
  const dialog = useRef(null);
  const [adding, setAdding] = useState(false);
  useLayoutEffect(() => {
    const el = dialog.current;
    el.showModal();
    function position() {
      if (!anchor) return;
      const box = anchor.getBoundingClientRect();
      if (!box.width) return close();
      el.style.left =
        Math.max(8, Math.min(box.left + box.width / 2 - 150, innerWidth - 308)) + "px";
      el.style.bottom = Math.max(8, innerHeight - box.top + 8) + "px";
      el.style.maxHeight = Math.max(96, box.top - 16) + "px";
    }
    position();
    window.addEventListener("resize", position);
    return () => {
      window.removeEventListener("resize", position);
      el.close();
    };
  }, [anchor, close]);
  useLayoutEffect(() => {
    if (adding) dialog.current.querySelector("input")?.focus();
  }, [adding]);
  function back() {
    if (adding) setAdding(false);
    else close();
  }
  return (
    <dialog
      aria-label={adding ? "添加已有账号" : "切换账号"}
      ref={dialog}
      onCancel={(event) => {
        event.preventDefault();
        back();
      }}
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
      className={
        "fixed overscroll-contain border border-content/10 bg-canvas text-content shadow-[0_10px_32px_rgba(0,0,0,.15)] " +
        (adding
          ? "!inset-0 m-auto !max-h-[92dvh] w-[min(94vw,408px)] max-w-none overflow-y-auto rounded-2xl p-6 backdrop:bg-black/25"
          : anchor
            ? "inset-auto m-0 w-[300px] overflow-y-auto rounded-2xl backdrop:bg-transparent"
            // Keep the whole bottom bar (4rem + 4px), safe inset and 8px
            // entrance motion outside the scrolling list, even on short screens.
            : "inset-x-0 top-auto bottom-0 mx-auto mb-0 max-h-[calc(100dvh-12px)] w-full max-w-none flex-col overflow-hidden rounded-t-3xl px-1 pb-[calc(4rem+12px+env(safe-area-inset-bottom))] open:flex backdrop:bg-black/30")
      }
    >
      {adding ? (
        <>
          <div className="flex items-center gap-3">
            <button
              className={iconButton + " -ml-2"}
              aria-label="返回账号菜单"
              onClick={back}
            >
              <Icon icon="lucide:arrow-left" />
            </button>
            <h2 className="text-xl font-bold">添加已有账号</h2>
          </div>
          <AuthForm adding />
        </>
      ) : (
        <>
          {!anchor && (
            <div className="flex min-h-12 shrink-0 items-center justify-between px-4 pt-2">
              <h2 className="text-lg font-bold">切换账号</h2>
              <button
                className={iconButton}
                aria-label="关闭账号菜单"
                onClick={close}
              >
                <Icon icon="lucide:x" />
              </button>
            </div>
          )}
          <AccountList
            add={() => setAdding(true)}
            close={close}
            manage={() => open("settings", "account")}
          />
        </>
      )}
    </dialog>
  );
}

export function OtherAccounts() {
  const { accounts, error, reload, removeAccount } = useAccounts();
  const [selected, select] = useState(null);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  async function remove() {
    setBusy(true);
    try {
      await removeAccount(selected);
      select(null);
    } catch (e) {
      setMessage(
        e instanceof TypeError ? "未能移除，请检查网络后重试。" : e.message,
      );
    } finally {
      setBusy(false);
    }
  }
  if (error) return <ListError reload={reload} />;
  if (!accounts.length) return null;
  return (
    <section
      aria-label="其他已登录账号"
      className="mb-3 border-y border-line py-4"
    >
      <h3 className="font-bold">此浏览器上的其他账号</h3>
      <p className="mt-1 mb-3 text-[13px] text-secondary">
        移除只会退出此浏览器上的登录，不会删除账号或归档。
      </p>
      {accounts.map((account) => (
        <div key={account.id} className="py-2">
          <div className="flex items-center gap-3">
            <Identity account={account} />
            <button
              className={iconButton}
              aria-label={"移除 @" + account.username}
              disabled={busy}
              onClick={() => {
                setMessage("");
                select(account.id);
              }}
            >
              <Icon icon="lucide:circle-minus" />
            </button>
          </div>
          {selected === account.id && (
            <div className="mt-2 flex flex-wrap justify-end gap-2">
              <button
                className={button}
                disabled={busy}
                onClick={() => select(null)}
              >
                取消
              </button>
              <button
                className={button + " text-danger"}
                disabled={busy}
                onClick={remove}
              >
                确认移除
              </button>
            </div>
          )}
        </div>
      ))}
      {message && (
        <p role="alert" className="text-sm text-danger">
          {message}
        </p>
      )}
    </section>
  );
}
