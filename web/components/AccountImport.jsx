"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { api, mutate, dateLabel, queryPath, useResource, viewerUrl } from "./client";
import { useSession } from "./SessionGate";
import { ProfilePreferences } from "./AccountIdentity";
import { useArchiveTransfer, useImportedLibrary } from "./ArchiveTransferProvider";
import { formatBytes } from "./StorageUsage";
import Icon from "./Icon";
import { mediaSurface } from "./mediaSurface";
import { button, field, muted, panel, primary, smallHeading } from "./styles";

function Bindings({ user, onChange, imports }) {
  const { refreshSession } = useSession();
  const [value, setValue] = useState("");
  const [data, setData] = useState(null);
  const [message, setMessage] = useState("");
  const [saving, setSaving] = useState(false);
  const [revision, refresh] = useState(0);
  const allowed = user.role === "admin" || user.canCaptureAccount;
  useEffect(() => {
    if (saving) return;
    const controller = new AbortController();
    api("/personal/bindings", { signal: controller.signal })
      .then((next) => {
        if (!controller.signal.aborted) setData(next);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setMessage(e.message);
      });
    return () => controller.abort();
  }, [revision, saving]);
  async function send(body) {
    if (saving) return;
    setSaving(true);
    try {
      const result = await mutate("/personal/bindings", "POST", body);
      setMessage(result.message);
      setData(result);
      if (body.handle) setValue("");
      refresh((n) => n + 1);
      refreshSession();
      onChange?.();
    } catch (e) {
      setMessage(e.message);
    } finally {
      setSaving(false);
    }
  }
  return (
    <section className={panel + " space-y-3 p-4"}>
      <div className="flex items-center justify-between">
        <h2 className={smallHeading}>
          <Icon icon="lucide:link-2" />
          绑定自己的 X 账号
        </h2>
        <button
          className="grid size-9 place-items-center rounded-full text-secondary hover:bg-hover"
          aria-label="刷新绑定状态"
          title="刷新绑定状态"
          disabled={saving}
          onClick={() => {
            setMessage("");
            refreshSession();
            refresh((n) => n + 1);
          }}
        >
          <Icon icon="lucide:refresh-cw" size={17} />
        </button>
      </div>
      <p className={muted}>
        没有导出包也可以填写自己的主页。
        {allowed
          ? "已有归档会直接关联。"
          : "管理员批准后才会关联或抓取这个账号。"}
        绑定仅用于整理归档，不能登录 X 或证明账号所有权。
      </p>
      <ProfilePreferences
        version={[imports, revision, user.xProfile?.uid, user.xProfile?.avatar]}
      />
      <form
        className="flex items-end gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          send({ handle: value });
        }}
      >
        <label className="min-w-0 grow text-sm font-semibold">
          X 用户名或主页链接
          <input
            value={value}
            onChange={(e) => setValue(e.target.value)}
            className={field}
            placeholder="@username"
            autoCapitalize="none"
            required
          />
        </label>
        <button
          className={primary + " min-h-10 shrink-0"}
          disabled={saving || !value.trim()}
        >
          {allowed ? "绑定账号" : "申请绑定"}
        </button>
      </form>
      {message && (
        <p role="status" className="text-sm text-link">
          {message}
        </p>
      )}
      {data?.items.map((item) => (
        <div
          key={item.id}
          className="flex items-center justify-between gap-2 border-t border-line pt-3 text-sm"
        >
          <strong className="min-w-0 wrap-anywhere">@{item.handle}</strong>
          {item.uid && item.state === "approved" ? (
            <span className="flex shrink-0 items-center gap-3">
              <span className={muted}>
                {user.xProfile?.uid === item.uid && user.xProfile.source === "binding"
                  ? "当前绑定" : "已保存"}
              </span>
              <Link
                href={"/authors/" + item.uid}
                prefetch={false}
                className="text-link"
              >
                查看归档
              </Link>
            </span>
          ) : (
            <span className={muted}>
              {
                {
                  pending: "等待管理员审批",
                  approved:
                    item.availability === "restricted"
                      ? "已保存 · 查看受保护归档需授权"
                      : item.availability === "failed"
                        ? "关联失败，请联系管理员恢复任务"
                        : "已批准，等待入库",
                  declined: "未通过",
                }[item.state]
              }
            </span>
          )}
        </div>
      ))}
      {!!data?.requests?.length && (
        <h3 className="pt-3 font-bold">待审批的绑定申请</h3>
      )}
      {data?.requests?.map((item) => (
        <div
          key={item.id}
          className="flex flex-wrap items-center gap-2 border-t border-line pt-3"
        >
          <div className="min-w-0 grow break-words text-sm">
            <strong>{item.username}</strong> 申请绑定 @{item.handle}
          </div>
          <button
            className={button}
            disabled={saving}
            onClick={() => send({ id: item.id, approve: false })}
          >
            拒绝
          </button>
          <button
            className={primary}
            disabled={saving}
            onClick={() => send({ id: item.id, approve: true })}
          >
            批准本账号
          </button>
        </div>
      ))}
    </section>
  );
}

const categories = [
  ["post", "帖子"],
  ["like", "喜欢"],
  ["bookmark", "书签"],
];

function RecentImport({ saved, choose }) {
  return (
    <section
      aria-label="最近导入"
      className="space-y-2 rounded-2xl border border-line p-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="flex items-center gap-2 font-bold">
          <Icon
            icon={saved.completed ? "lucide:circle-check" : "lucide:history"}
            size={18}
          />
          {saved.completed ? "上次已导入" : "已保存导入进度"}
        </h3>
        <span className="text-xs text-secondary">
          {dateLabel(saved.updatedAt, true)}
        </span>
      </div>
      <p className="wrap-anywhere text-sm">
        <strong>@{saved.handle}</strong> 累计已保存 {saved.records} 条记录、
        {saved.files} 个媒体（{formatBytes(saved.bytes)}）
      </p>
      {saved.partialBytes > 0 && (
        <p className="text-sm text-link">
          另有 {formatBytes(saved.partialBytes)} 的分片已上传
        </p>
      )}
      {!saved.completed && (
        <>
          <p className={muted}>
            重新选择原 ZIP 并确认。浏览器会核对内容，只上传缺少的记录和分片。
          </p>
          <button className={primary} onClick={choose}>
            <Icon icon="lucide:play" size={16} />
            继续上次导入
          </button>
        </>
      )}
    </section>
  );
}

function Uploader() {
  const fileInput = useRef(null);
  const {
    preview,
    includeMedia,
    setIncludeMedia,
    phase,
    progress,
    notice,
    error,
    inspect,
    upload,
    cancel,
    pause,
  } = useArchiveTransfer();
  const library = useImportedLibrary();
  const { data, error: checkpointError } = useResource(
    ["idle", "reading", "ready"].includes(phase)
      ? "/personal/import/checkpoint"
      : null,
    library.revision,
    true,
  );
  const saved = data?.resume;
  const matching =
    preview && saved && String(saved.uid) === preview.account.uid;
  const resuming = matching && !saved.completed;
  const counts = progress?.counts;
  const choose = () => fileInput.current.click();
  const transferring = phase === "uploading" || phase === "pausing";
  const summary = useMemo(() => {
    if (!preview) return null;
    const counts = { post: 0, like: 0, bookmark: 0 };
    for (const { kind } of preview.entries) counts[kind]++;
    const size = preview.media.reduce((bytes, item) => bytes + item.size, 0);
    return { counts, mib: Math.ceil(size / 1048576) };
  }, [preview]);

  return (
    <section className={panel + " space-y-3 p-4"}>
      <h2 className={smallHeading}>
        <Icon icon="lucide:archive-restore" />从 X 导出包导入
      </h2>
      <p className={muted + " leading-relaxed"}>
        请只导入你自己的账号数据。选择{" "}
        <a
          className="text-link hover:underline"
          target="_blank"
          rel="noreferrer"
          href="https://help.x.com/en/managing-your-account/how-to-download-your-x-archive"
        >
          X 导出的 ZIP
        </a>
        ，或同时选择 account.js
        和帖子、喜欢、书签数据文件。浏览器先在本机预览，确认后只上传账号标识、所列记录和勾选的媒体。不会上传
        ZIP 原件、私信或账号邮箱。
      </p>
      <input
        ref={fileInput}
        type="file"
        multiple
        hidden
        accept=".zip,.js,.json"
        onChange={(e) => {
          const files = [...e.target.files];
          e.target.value = "";
          inspect(files);
        }}
      />
      {phase === "idle" && saved && (
        <RecentImport saved={saved} choose={choose} />
      )}
      {phase === "idle" && checkpointError && (
        <p className={muted}>
          暂时无法查看上次进度。你仍可选择原 ZIP，确认时会再核对已保存的内容。
        </p>
      )}
      {preview && (
        <div className="space-y-2 rounded-2xl border border-line p-4">
          <p className="wrap-anywhere font-bold">
            {preview.account.name}{" "}
            <span className="font-normal text-secondary">
              @{preview.account.handle}
            </span>
          </p>
          {matching && phase === "ready" && (
            <p className="text-sm text-link">
              已识别此账号。确认后会逐项核对，跳过已保存的记录和分片。
            </p>
          )}
          {saved && !saved.completed && !matching && phase === "ready" && (
            <p className={muted}>
              上次的导入进度属于 @{saved.handle}
              。当前选择的另一个账号将单独导入。
            </p>
          )}
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-sm">
            {categories.map(([kind, label]) => (
              <span key={kind}>
                <strong>{summary.counts[kind]}</strong> {label}
              </span>
            ))}
          </div>
          {!!preview.media.length && (
            <label className="flex cursor-pointer items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={includeMedia}
                disabled={transferring || phase === "paused"}
                onChange={(e) => setIncludeMedia(e.target.checked)}
              />
              同时导入 {preview.media.length} 个媒体（{summary.mib} MiB）
            </label>
          )}
          {!!preview.skipped && (
            <p className={muted}>
              已跳过 {preview.skipped} 个不支持或超出限制的项目。
            </p>
          )}
          <p className={muted}>
            仅自己可见。重复导入会更新同一账号的已有记录。单个媒体上限 512
            MiB，每位用户共 10 GiB。
          </p>
        </div>
      )}
      {progress && (
        <div className="space-y-2">
          <div className="flex items-center justify-between gap-3 text-sm font-bold">
            <span className="wrap-anywhere" role="status">
              {phase === "pausing"
                ? "正在暂停…"
                : phase === "paused"
                  ? "已暂停"
                  : phase === "failed"
                    ? "导入未完成"
                    : progress.text}
            </span>
            <span className="tabular-nums">{progress.percent}%</span>
          </div>
          <div
            role="progressbar"
            aria-label="导入进度"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={progress.percent}
            className="h-1.5 overflow-hidden rounded-full bg-accent/15"
          >
            <div
              className="h-full rounded-full bg-accent motion-safe:transition-[width] motion-safe:duration-200"
              style={{ width: progress.percent + "%" }}
            />
          </div>
          {counts && (
            <p className="text-sm tabular-nums text-secondary">
              已跳过 {counts.skippedEntries} 条记录、{counts.skippedFiles}{" "}
              个完整媒体
              {phase !== "done" && <> · 复用 {counts.resumedParts} 个分片</>}
            </p>
          )}
        </div>
      )}
      {phase !== "done" && (
        <p className={muted}>
          切换站内页面时会继续导入。刷新或关闭网页后，重新选择同一个 ZIP
          并确认即可续传。
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        {phase === "reading" ? (
          <span className={muted} role="status">
            在本机读取文件…
          </span>
        ) : transferring ? (
          <button
            className={button}
            disabled={phase === "pausing"}
            onClick={pause}
          >
            <Icon icon="lucide:pause" size={16} />
            暂停
          </button>
        ) : preview ? (
          <button className={primary} onClick={upload}>
            {phase === "paused"
              ? "继续导入"
              : phase === "failed"
                ? "重试导入"
                : resuming
                  ? "确认续传"
                  : "确认导入"}
          </button>
        ) : (
          <button className={button} onClick={choose}>
            <Icon icon="lucide:file-up" size={18} />
            选择 X 导出包
          </button>
        )}
        {(preview || phase === "reading") && (
          <button className={button} onClick={cancel}>
            取消
          </button>
        )}
      </div>
      {error && (
        <p role="alert" className="text-sm text-danger">
          {error}
        </p>
      )}
      {notice && (
        <p role="status" className="text-sm text-link">
          {notice}
        </p>
      )}
    </section>
  );
}

function Library({ initialUid }) {
  const [uid, setUid] = useState(initialUid);
  const [kind, setKind] = useState("post");
  const [page, setPage] = useState(1);
  const [q, setQuery] = useState("");
  const [draft, setDraft] = useState("");
  const start = useRef(null);
  const { data, error } = useResource(
    queryPath("/personal/library", { uid, kind, page, q }),
  );
  const [accounts, setAccounts] = useState([]);
  useEffect(() => {
    if (data) setAccounts(data.accounts);
  }, [data]);
  if (error)
    return (
      <p className="p-4 text-danger" role="alert">
        {error}
      </p>
    );
  if (!accounts.length) return null;
  const account = accounts.find((a) => a.uid === uid) || accounts[0];
  function jump(to) {
    setPage(to);
    start.current.scrollIntoView({ block: "start" });
  }
  return (
    <section aria-label="我的导出记录" ref={start} className="scroll-mt-16">
      <div className="space-y-3 p-4 pb-1">
        <h2 className={smallHeading}>
          <Icon icon="lucide:lock-keyhole" />
          我的导出记录
        </h2>
        <select
          aria-label="导出账号"
          className={field}
          value={account.uid}
          onChange={(e) => {
            setUid(e.target.value);
            setPage(1);
            setQuery("");
            setDraft("");
          }}
        >
          {accounts.map((a) => (
            <option key={a.uid} value={a.uid}>
              {a.name} @{a.handle}
            </option>
          ))}
        </select>
        <form
          role="search"
          className="flex items-center gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            setPage(1);
            setQuery(draft.trim());
          }}
        >
          <input
            type="search"
            aria-label="搜索我的导出记录"
            maxLength={200}
            placeholder="搜索我的导出记录"
            className="min-h-10 min-w-0 grow rounded-full bg-surface px-4 text-sm"
            value={draft}
            onChange={(e) => {
              setDraft(e.target.value);
              if (!e.target.value) {
                setQuery("");
                setPage(1);
              }
            }}
          />
          <button className={button}>搜索</button>
        </form>
      </div>
      <div className="flex border-b border-line">
        {categories.map(([value, label]) => (
          <button
            key={value}
            className="group flex flex-1 justify-center text-secondary hover:bg-content/[.05] aria-pressed:font-bold aria-pressed:text-content"
            aria-pressed={kind === value}
            onClick={() => {
              setKind(value);
              setPage(1);
            }}
          >
            <span className="relative py-3">
              {label}
              <span className="absolute inset-x-0 bottom-0 h-1 rounded-full group-aria-pressed:bg-accent" />
            </span>
          </button>
        ))}
      </div>
      {!data ? (
        <p role="status" className={muted + " p-4"}>
          正在读取…
        </p>
      ) : !data.total ? (
        <p className={muted + " p-4"}>
          {q ? "没有匹配的记录" : "此分类还没有导入记录"}
        </p>
      ) : (
        <>
          {data.entries.map((item) => (
            <article
              key={item.id}
              className="space-y-2 border-b border-line px-4 py-3"
            >
              <header className="flex items-center gap-2 text-sm text-secondary">
                {item.kind === "post" && (
                  <strong className="truncate text-content">
                    @{account.handle}
                  </strong>
                )}
                {item.createdAt && (
                  <time dateTime={item.createdAt}>
                    {dateLabel(item.createdAt)}
                  </time>
                )}
                <a
                  rel="noreferrer"
                  target="_blank"
                  className="ml-auto shrink-0 text-link hover:underline"
                  href={"https://x.com/i/status/" + item.id}
                >
                  查看原帖 ↗
                </a>
              </header>
              <p className="whitespace-pre-wrap wrap-anywhere text-[length:calc(15px+var(--reading-adjust,0px))]">
                {item.text || "导出包仅包含帖子编号 " + item.id}
              </p>
              {!!item.media?.length && (
                <div
                  className={
                    "grid gap-1 overflow-hidden rounded-2xl border border-line " +
                    (item.media.length > 1 ? "grid-cols-2" : "")
                  }
                >
                  {item.media.map((asset, i) =>
                    asset.kind === "video" ? (
                      <video
                        key={asset.url}
                        {...mediaSurface}
                        controlsList="nodownload"
                        draggable={false}
                        className="max-h-[65dvh] w-full self-center bg-black [-webkit-touch-callout:none]"
                        playsInline
                        controls
                        preload="metadata"
                        src={viewerUrl(asset.url)}
                      />
                    ) : (
                      <a
                        key={asset.url}
                        {...mediaSurface}
                        className="grid place-items-center bg-surface [-webkit-touch-callout:none]"
                        href={viewerUrl(asset.url)}
                        target="_blank"
                        rel="noreferrer"
                      >
                        <img
                          className="max-h-[65dvh] w-full object-contain [-webkit-touch-callout:none]"
                          draggable={false}
                          src={viewerUrl(asset.url)}
                          loading="lazy"
                          alt={"帖子附图 " + (i + 1)}
                        />
                      </a>
                    ),
                  )}
                </div>
              )}
            </article>
          ))}
          <div className="flex items-center justify-between gap-2 p-4">
            <button
              className={button}
              disabled={page <= 1}
              onClick={() => jump(page - 1)}
            >
              上一页
            </button>
            <span className={muted}>
              {page} / {Math.ceil(data.total / data.pageSize)} 页
            </span>
            <button
              className={button}
              disabled={page * data.pageSize >= data.total}
              onClick={() => jump(page + 1)}
            >
              下一页
            </button>
          </div>
        </>
      )}
    </section>
  );
}

export default function AccountImport({ user, onChange }) {
  const library = useImportedLibrary();
  return (
    <>
      <Bindings user={user} onChange={onChange} imports={library.revision} />
      <Uploader />
      <Library key={library.revision} initialUid={library.uid} />
    </>
  );
}
