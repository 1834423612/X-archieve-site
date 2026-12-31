"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { api, mutate, setViewer } from "./client";
import {
  ArchiveTransferProvider,
  endArchiveTransfer,
} from "./ArchiveTransferProvider";
import Icon from "./Icon";
import { clearReadingHistory } from "./reading-position";
import { clearPollResults } from "./usePollResult";
import { button, field, primary } from "./styles";

const Session = createContext(null);
const AuthorAliases = createContext(null);
const noAliases = Object.freeze({});
export const useAuthorAliases = () => useContext(AuthorAliases) || noAliases;
const sessionEvent = "archive.session.changed";
export const useSession = () => useContext(Session);

function clearReaderState() {
  endArchiveTransfer();
  clearReadingHistory();
  clearPollResults();
  for (const name of ["archive_collection", "archive_timeline_kind"]) {
    document.cookie = name + "=; Path=/; Max-Age=0; SameSite=Strict";
  }
  try {
    for (const key of Object.keys(sessionStorage)) {
      if (key.startsWith("archive.ui.")) sessionStorage.removeItem(key);
    }
    localStorage.removeItem("archive.viewer.sound");
    // Seek intervals and playback speed are browser settings, not account data.
  } catch {
    // Access to browser storage may be blocked.
  }
}

function leaveSession() {
  clearReaderState();
  // A document boundary drops the in-memory feed, claims, drafts and player.
  document.documentElement.hidden = true;
  location.replace("/");
}

function broadcastChange() {
  try {
    localStorage.setItem(sessionEvent, String(Date.now()));
  } catch {
    // Visibility and page restoration also recheck the server session.
  }
}

function validUser(user) {
  return (
    !!user &&
    ["admin", "user"].includes(user.role) &&
    typeof user.username === "string" &&
    !!user.id
  );
}

// One in-memory list per authenticated document, shared by the desktop
// rail, compact bar, drawer and settings. Never cache other logins on disk.
const DeviceAccounts = createContext(null);
const accountsEvent = "archive.accounts.changed";
export const useDeviceAccounts = () => useContext(DeviceAccounts);

function DeviceAccountsProvider({ currentId, children }) {
  const [list, setList] = useState({ accounts: [], error: false });
  const request = useRef(null);
  const freshUntil = useRef(0);

  const accept = useCallback((result) => {
    const rows = result?.accounts;
    if (
      result?.currentId !== currentId || !Array.isArray(rows) ||
      !rows.some((a) => a?.id === currentId) || !rows.every(validUser)
    ) {
      setList({ accounts: [], error: true });
      return;
    }
    setList({ accounts: rows.filter((a) => a.id !== currentId), error: false });
  }, [currentId]);

  const load = useCallback((force = false) => {
    if (!force && (request.current || Date.now() < freshUntil.current)) return;
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    function finish(result) {
      if (controller.signal.aborted) return;
      request.current = null;
      freshUntil.current = Date.now() + 60_000;
      accept(result);
    }
    api("/auth/accounts", { signal: controller.signal }).then(finish, () => finish(null));
  }, [accept]);

  useEffect(() => {
    load();
    function changed(event) {
      if (event.key === accountsEvent) load(true);
    }
    function visible() {
      if (!document.hidden) load();
    }
    window.addEventListener("storage", changed);
    document.addEventListener("visibilitychange", visible);
    return () => {
      request.current?.abort();
      request.current = null;
      window.removeEventListener("storage", changed);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [load]);

  async function removeAccount(id) {
    const result = await mutate("/auth/remove", "POST", { id });
    request.current?.abort();
    request.current = null;
    freshUntil.current = 0;
    accept(result);
    try {
      localStorage.setItem(accountsEvent, String(Date.now()));
    } catch {
      // A later menu open can refresh the list without storage access.
    }
  }

  return (
    <DeviceAccounts.Provider value={{ ...list, load, removeAccount }}>
      {children}
    </DeviceAccounts.Provider>
  );
}

export function AuthForm({ setup = false, adding = false }) {
  const [register, setRegister] = useState(setup);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  async function submit(event) {
    event.preventDefault();
    if (pending) return;
    const values = Object.fromEntries(new FormData(event.currentTarget));
    setPending(true);
    setError("");
    try {
      const { user } = await mutate(
        adding ? "/auth/add" : register ? "/auth/register" : "/auth/login",
        "POST",
        values,
      );
      if (!validUser(user)) throw new Error("未能确认登录状态，请重试。");
      clearReaderState();
      broadcastChange();
      document.documentElement.hidden = true;
      if (adding) location.replace("/");
      else location.reload();
    } catch (e) {
      setError(
        e instanceof TypeError
          ? "无法连接备份站，请检查网络后重试。"
          : e.message,
      );
      setPending(false);
    }
  }
  return (
    <>
      {!adding && (
        <h1 className="mt-5 text-[28px] font-extrabold tracking-tight">
          {setup ? "创建管理员" : register ? "创建备份站账号" : "登录备份站"}
        </h1>
      )}
      <p className="mt-2 text-[15px] leading-6 text-secondary">
        {setup ? (
          <>
            请使用服务器本机{" "}
            <code className="break-all">.state/admin-setup.txt</code>{" "}
            中的一次性初始化码。
          </>
        ) : adding ? (
          "使用已有的本站账号登录。添加后将切换到该账号，其他账号仍保持登录。"
        ) : (
          "使用本站独立账号。请勿输入 X 的登录密码。"
        )}
      </p>
      <form className="mt-6 space-y-4" onSubmit={submit} key={String(register)}>
        <label className="block font-semibold">
          用户名
          <input
            className={field + " min-h-12 text-base font-normal"}
            name="username"
            autoComplete="username"
            autoCapitalize="none"
            spellCheck={false}
            required
            maxLength={32}
            minLength={3}
            pattern="[A-Za-z0-9_][A-Za-z0-9_.\-]{2,31}"
            title="3 至 32 位英文字母、数字或下划线，可在首位之后加入点或短横线"
          />
        </label>
        <label className="block font-semibold">
          密码
          <input
            className={field + " min-h-12 text-base font-normal"}
            name="password"
            type="password"
            autoComplete={register ? "new-password" : "current-password"}
            required
            minLength={register ? 12 : undefined}
          />
        </label>
        {register && (
          <p className="text-sm leading-5 text-secondary">
            用户名为 3 至 32
            位英文字母、数字或下划线，首位后可用点和短横线。密码为 12 至 128
            个字符。
          </p>
        )}
        {setup && (
          <label className="block font-semibold">
            初始化码
            <input
              className={field + " min-h-12 text-base font-normal"}
              name="setupCode"
              type="password"
              autoComplete="one-time-code"
              required
            />
          </label>
        )}
        {error && (
          <p role="alert" className="text-sm text-danger">
            {error}
          </p>
        )}
        <button
          className={primary + " min-h-12 w-full text-base disabled:opacity-60"}
          disabled={pending}
        >
          {pending
            ? "请稍候…"
            : setup
              ? "创建管理员"
              : register
                ? "创建账号"
                : "登录"}
        </button>
        {!setup && !adding && (
          <button
            type="button"
            className={button + " min-h-12 w-full text-base"}
            disabled={pending}
            onClick={() => {
              setError("");
              setRegister(!register);
            }}
          >
            {register ? "返回登录" : "注册账号"}
          </button>
        )}
      </form>
    </>
  );
}

export default function SessionGate({ children }) {
  useEffect(() => {
    // Reserve space only on platforms whose scrollbars actually take space.
    const probe = document.createElement("div");
    probe.style.cssText =
      "position:fixed;visibility:hidden;overflow:scroll;width:60px;height:60px";
    document.body.append(probe);
    if (probe.offsetWidth > probe.clientWidth)
      document.documentElement.style.scrollbarGutter = "stable";
    probe.remove();
  }, []);
  const [session, setSession] = useState(null);
  const edits = useRef(0);
  const setAuthorAlias = useCallback(({ id, alias }) => {
    edits.current++;
    setSession((current) => {
      if (!current?.user) return current;
      const authorAliases = { ...current.authorAliases };
      if (alias) authorAliases[id] = alias;
      else delete authorAliases[id];
      return { ...current, authorAliases };
    });
  }, []);
  const [attempt, retry] = useState(0);
  const scope = useRef();
  const setXProfile = useCallback((xProfile) => {
    setSession((current) =>
      current?.user
        ? { ...current, user: { ...current.user, xProfile } }
        : current,
    );
  }, []);
  const refreshSession = useCallback(() => retry((n) => n + 1), []);
  // A restored document stays hidden until the new session has rendered.
  useLayoutEffect(() => {
    if (session) document.documentElement.hidden = false;
  }, [session]);
  useEffect(() => {
    let controller;
    let recheck;
    async function check(retried = false) {
      clearTimeout(recheck);
      controller?.abort();
      const request = new AbortController();
      controller = request;
      const { signal } = request;
      const deadline = setTimeout(() => request.abort("timeout"), 20_000);
      try {
        const generation = edits.current;
        const result = await api("/auth/session", { signal });
        if (signal.aborted) return;
        if (result.user !== null && !validUser(result.user))
          throw new Error("Invalid session");
        const user = result.user;
        const next =
          user && JSON.stringify([user.id, user.role, !!user.canViewProtected, !!user.canExport]);
        if (scope.current !== undefined && scope.current !== next)
          return leaveSession();
        scope.current = next;
        setViewer(user);
        if (!user) clearReaderState();
        const stale = generation !== edits.current;
        setSession((current) =>
          stale && user && current?.user?.id === user.id
            ? { ...result, authorAliases: current.authorAliases }
            : result,
        );
      } catch (error) {
        if (
          controller !== request ||
          (signal.aborted && signal.reason !== "timeout")
        )
          return;
        // Only an already verified, visible session may bridge a transient
        // network failure. Restored documents must still pass a fresh check.
        const temporary =
          signal.reason === "timeout" ||
          error instanceof TypeError ||
          [200, 408, 429].includes(error.status) ||
          error.status >= 500;
        if (
          !retried &&
          scope.current &&
          !document.documentElement.hidden &&
          temporary
        ) {
          recheck = setTimeout(() => check(true), 600);
        } else if (scope.current && temporary) {
          // Hide account content but retain the selected local ZIP. A
          // different identity still takes the full leaveSession path.
          setSession((current) => ({ user: current?.user, failed: true }));
        } else {
          endArchiveTransfer();
          setSession({ failed: true });
        }
      } finally {
        clearTimeout(deadline);
      }
    }
    function expired() {
      clearTimeout(recheck);
      controller?.abort();
      clearReaderState();
      setViewer(null);
      setSession({ user: null });
    }
    function changed(event) {
      if (event.key === sessionEvent) leaveSession();
    }
    function visible() {
      if (!document.hidden) check();
    }
    function hide(event) {
      if (event.persisted) {
        clearTimeout(recheck);
        controller?.abort();
        document.documentElement.hidden = true;
      }
    }
    function restore(event) {
      if (event.persisted) check();
    }
    check();
    window.addEventListener("archive-session-expired", expired);
    window.addEventListener("archive-account-changed", leaveSession);
    window.addEventListener("storage", changed);
    window.addEventListener("pagehide", hide);
    window.addEventListener("pageshow", restore);
    window.addEventListener("online", visible);
    document.addEventListener("visibilitychange", visible);
    return () => {
      clearTimeout(recheck);
      controller?.abort();
      window.removeEventListener("archive-session-expired", expired);
      window.removeEventListener("archive-account-changed", leaveSession);
      window.removeEventListener("storage", changed);
      window.removeEventListener("pagehide", hide);
      window.removeEventListener("pageshow", restore);
      window.removeEventListener("online", visible);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [attempt]);

  function signedOut() {
    broadcastChange();
    leaveSession();
  }
  async function logout() {
    await mutate("/auth/logout", "POST", {});
    signedOut();
  }
  async function switchAccount(id) {
    const result = await mutate("/auth/switch", "POST", { id });
    if (!validUser(result.user) || result.user.id !== id)
      throw new Error("未能确认当前账号，请刷新页面。");
    signedOut();
  }
  const user = session?.user;
  const gate = (
    <SessionStatus
      session={session}
      retry={() => {
        setSession(user ? { user, failed: true, checking: true } : null);
        refreshSession();
      }}
    />
  );
  if (user) {
    const admin = user.role === "admin";
    const capture = admin || user.canCaptureAccount || user.canCapturePost;
    return (
      <Session.Provider
        value={{
          user,
          admin,
          capture,
          logout,
          signedOut,
          switchAccount,
          setXProfile,
          setAuthorAlias,
          refreshSession,
        }}
      >
        <AuthorAliases.Provider value={session.authorAliases}>
          <ArchiveTransferProvider key={user.id} suspended={session.failed}>
            {session.failed ? gate : (
              <DeviceAccountsProvider currentId={user.id}>
                {children}
              </DeviceAccountsProvider>
            )}
          </ArchiveTransferProvider>
        </AuthorAliases.Provider>
      </Session.Provider>
    );
  }
  return gate;
}

function SessionStatus({ session, retry }) {
  return (
    <main className="mx-auto flex min-h-dvh w-full max-w-[424px] flex-col justify-center px-6 py-10 text-content">
      <div className="flex items-center gap-2 text-xl font-extrabold">
        <Icon icon="archive:box" size={30} />
        备份站
      </div>
      {!session || session.checking ? (
        <p className="mt-6 text-sm text-secondary" role="status">
          正在确认登录状态…
        </p>
      ) : session.failed ? (
        <>
          <p className="mt-6" role="alert">
            无法确认登录状态，请检查网络连接。
          </p>
          <button
            className={button + " mt-4"}
            onClick={retry}
          >
            重新检查
          </button>
        </>
      ) : (
        <AuthForm
          key={String(session.setupRequired)}
          setup={!!session.setupRequired}
        />
      )}
    </main>
  );
}
