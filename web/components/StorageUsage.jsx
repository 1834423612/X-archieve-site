"use client";

import { useState } from "react";
import Icon from "./Icon";
import { useResource } from "./client";
import { textButton } from "./styles";

const count = (n) => (Number.isFinite(n) ? n.toLocaleString("zh-CN") : "—");
const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
export function formatBytes(n) {
  if (!Number.isFinite(n) || n < 0) return "—";
  let i = 0;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i++;
  }
  return (
    n.toLocaleString("zh-CN", { maximumFractionDigits: 2 }) + " " + units[i]
  );
}

export default function StorageUsage({ revision = 0 }) {
  const [refresh, setRefresh] = useState(0);
  const { data, error } = useResource("/storage", [revision, refresh]);
  // Missing statistics must not turn into a misleading zero-byte count.
  const stats =
    Number.isFinite(data?.bytes) && Number.isFinite(data?.files) ? data : null;
  return (
    <section
      aria-label="归档存储"
      className="border-b border-line tabular-nums"
    >
      <details className="group/storage">
        <summary className="flex min-h-12 list-none items-center gap-2 px-4 py-2 text-sm transition-colors hover:bg-hover">
          <Icon
            icon="lucide:hard-drive"
            className="shrink-0 text-secondary"
            size={18}
          />
          <span className="shrink-0 font-bold">归档存储</span>
          <span className="ml-auto min-w-0 text-right text-secondary">
            {stats ? (
              <>
                {count(stats.files)} 份文件 ·{" "}
                <b
                  className="whitespace-nowrap text-content"
                  title={count(stats.bytes) + " 字节"}
                >
                  {formatBytes(stats.bytes)}
                </b>
              </>
            ) : error || data ? (
              "暂时不可用"
            ) : (
              "统计中…"
            )}
          </span>
          <Icon
            icon="lucide:chevron-down"
            size={16}
            className="shrink-0 text-secondary motion-safe:transition-transform group-open/storage:rotate-180"
          />
        </summary>
        <div className="px-4 pb-3 text-sm">
          {stats && (
            <>
              <dl className="space-y-1.5 py-2">
                {[
                  [
                    "去重后",
                    count(stats.images) +
                      " 张图片 · " +
                      count(stats.videos) +
                      " 段视频",
                  ],
                  [
                    "文件引用",
                    count(stats.references) +
                      " 处 · 共享 " +
                      count(stats.sharedFiles) +
                      " 份",
                  ],
                  ["复用节省", formatBytes(stats.savedBytes)],
                  [
                    "已保存副本",
                    count(stats.replicas) +
                      " 份 · " +
                      formatBytes(stats.replicaBytes),
                  ],
                  ["R2", formatBytes(stats.r2Bytes)],
                  ["本地", formatBytes(stats.localBytes)],
                ].map(([label, value]) => (
                  <div key={label} className="flex justify-between gap-3">
                    <dt className="shrink-0 text-secondary">{label}</dt>
                    <dd className="text-right font-medium">{value}</dd>
                  </div>
                ))}
              </dl>
              <p className="text-[13px] leading-5 text-secondary">
                全站已校验的媒体按内容去重，含头像和横幅。同一文件在本地和 R2
                各存一份时，副本占用分别计算。
              </p>
            </>
          )}
          <button
            type="button"
            className={textButton + " mt-1 min-h-9"}
            disabled={!data && !error}
            onClick={() => setRefresh((n) => n + 1)}
          >
            <Icon icon="lucide:refresh-cw" size={15} />
            刷新存储统计
          </button>
        </div>
      </details>
    </section>
  );
}
