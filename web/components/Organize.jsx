"use client";

import Link from "next/link";
import { useState } from "react";
import { dateLabel, mutate, useResource } from "./client";
import { ErrorBox, Loading } from "./Shared";
import { button, muted } from "./styles";

export default function Organize({ refresh }) {
  const [open, setOpen] = useState(false);
  const [revision, setRevision] = useState(0);
  const [selected, setSelected] = useState([]);
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [error, setError] = useState("");
  const result = useResource(open ? "/organize" : null, revision);
  const reload = () => setRevision((r) => r + 1);
  function toggle(id) {
    setConfirm(false);
    setSelected((ids) =>
      ids.includes(id)
        ? ids.filter((existing) => existing !== id)
        : [...ids, id],
    );
  }
  async function release(id) {
    setBusy(true);
    setError("");
    try {
      await mutate("/exclusions/x/" + encodeURIComponent(id), "DELETE");
      setFeedback("已允许再次归档帖子 " + id + "。再次采集后才会出现正文。");
      reload();
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }
  async function remove() {
    setBusy(true);
    setError("");
    setFeedback("");
    try {
      await mutate("/organize/delete", "POST", { ids: selected });
      setFeedback(`已删除选中的 ${selected.length} 条本地帖子。`);
      setSelected([]);
      setConfirm(false);
      reload();
      refresh();
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <details
      className="my-6 border-y border-line py-3"
      onToggle={(e) => setOpen(e.currentTarget.open)}
    >
      <summary className="py-1 text-lg font-semibold">整理归档</summary>
      {result.error ? (
        <ErrorBox text={result.error} retry={reload} />
      ) : !result.data ? (
        <Loading />
      ) : (
        <>
          <h3 className="mt-3 mb-1 font-semibold">重复媒体</h3>
          <p className={muted}>
            下列帖子引用同一份文件。勾选要删除的帖子，保留的帖子仍可读取媒体。
          </p>
          {result.data.duplicates.length ? (
            <fieldset
              disabled={busy}
              aria-label="含重复媒体的帖子"
              className="mt-3 divide-y divide-line"
            >
              {result.data.duplicates.map((group) => (
                <div key={group.sha} className="py-3">
                  <div className="text-xs text-secondary">
                    <span title={group.sha}>{group.sha.slice(0, 12)}</span> ·{" "}
                    {group.bytes.toLocaleString()} 字节 · {group.references}{" "}
                    处引用
                  </div>
                  {group.posts.map((p) => (
                    <div key={p.id} className="mt-2 flex items-baseline gap-2">
                      <label className="flex min-w-0 flex-1 items-baseline gap-2">
                        <input
                          type="checkbox"
                          checked={selected.includes(p.id)}
                          onChange={() => toggle(p.id)}
                        />
                        <span className="line-clamp-2 wrap-anywhere">
                          {p.text || p.id}
                        </span>
                      </label>
                      <Link
                        className="shrink-0 text-xs text-link hover:underline"
                        href={"/posts/" + encodeURIComponent(p.id)}
                      >
                        查看帖子
                      </Link>
                    </div>
                  ))}
                </div>
              ))}
            </fieldset>
          ) : (
            <p className="mt-2 text-sm text-secondary">未发现重复媒体。</p>
          )}
          {selected.length > 0 && (
            <div className="my-3 rounded-md border border-danger/35 p-3">
              {confirm ? (
                <>
                  <p className="mb-2 text-sm">
                    确定删除选中的 {selected.length}{" "}
                    条帖子？这些帖子将加入排除记录。
                  </p>
                  <button
                    className={button}
                    disabled={busy}
                    onClick={() => setConfirm(false)}
                  >
                    取消
                  </button>{" "}
                  <button
                    className={button + " text-danger"}
                    disabled={busy}
                    onClick={remove}
                  >
                    确认删除所选帖子
                  </button>
                </>
              ) : (
                <button className={button} onClick={() => setConfirm(true)}>
                  删除所选帖子（{selected.length}）
                </button>
              )}
            </div>
          )}
          {result.data.operations?.length > 0 && (
            <section className="mt-4">
              <div className="flex items-center justify-between">
                <h3 className="font-semibold">最近删除</h3>
                <button className="text-sm text-link hover:underline" onClick={reload}>刷新清理进度</button>
              </div>
              <ul className="divide-y divide-line">
                {result.data.operations.map((op) => (
                  <li key={op.operationId} className="py-2 text-sm">
                    <p>已删除 {op.excluded.length} 条帖子 · 保留 {op.sharedObjects} 份共享文件</p>
                    <p className={muted}>副本清理：完成 {op.cleanup.succeeded ?? 0}，待处理 {(op.cleanup.ready ?? 0) + (op.cleanup.leased ?? 0)}，需检查 {(op.cleanup.paused ?? 0) + (op.cleanup.dead_letter ?? 0)}</p>
                  </li>
                ))}
              </ul>
            </section>
          )}
          <h3 className="mt-4 mb-1 font-semibold">排除记录</h3>
          {result.data.exclusions.length ? (
            <ul className="text-sm">
              {result.data.exclusions.map((p) => (
                <li key={p.id} className="flex justify-between gap-2 py-1">
                  <span>帖子 {p.id}</span>
                  <time className="text-secondary">
                    {dateLabel(p.excludedAt, true)}
                  </time>
                  <button className="text-link hover:underline" disabled={busy} onClick={() => release(p.id)}>允许再次归档</button>
                </li>
              ))}
            </ul>
          ) : (
            <p className={muted}>没有已排除的帖子。</p>
          )}
          <h3 className="mt-4 mb-1 font-semibold">作者图片过滤规则</h3>
          {result.data.rules.length ? (
            <ul className="text-sm">
              {result.data.rules.map((rule) => (
                <li key={rule.author + rule.sha} className="py-1">
                  作者 {rule.author} ·{" "}
                  <span title={rule.sha}>{rule.sha.slice(0, 12)}</span>
                </li>
              ))}
            </ul>
          ) : (
            <p className={muted}>尚未添加规则。打开已归档的图片即可设置。</p>
          )}
        </>
      )}
      {feedback && (
        <p className="mt-2 text-sm text-link" role="status">
          {feedback}
        </p>
      )}
      {error && <ErrorBox text={error} />}
    </details>
  );
}
