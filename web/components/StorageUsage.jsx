"use client";

import { useState } from "react";
import Icon from "./Icon";
import { useResource } from "./client";
import { useSession } from "./SessionGate";
import { iconButton, textButton } from "./styles";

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

const usd = new Intl.NumberFormat("zh-CN", {
  style: "currency",
  currency: "USD",
  minimumFractionDigits: 2,
  maximumFractionDigits: 4,
});

function validEstimate(cost) {
  return (
    cost?.currency === "USD" &&
    cost.storageClass === "Standard" &&
    [
      cost.storedBytes,
      cost.reclaimableBytes,
      cost.reclaimableFiles,
      cost.billableGB,
      cost.rateUSD,
      cost.monthlyUSD,
    ].every((n) => Number.isFinite(n) && n >= 0)
  );
}

function R2Estimate({ cost, summary = false }) {
  return (
    <section
      aria-label="R2 月存储费估算"
      className={
        summary
          ? "mt-4 space-y-2 border-t border-line pt-4"
          : "mb-1 space-y-1.5 border-b border-line py-3"
      }
    >
      {summary && (
        <div className="flex flex-wrap items-baseline justify-between gap-x-3 text-[17px] font-bold">
          <h3>R2 月存储费估算</h3>
          <span>{usd.format(cost.monthlyUSD)}/月</span>
        </div>
      )}
      <h3 className="flex flex-wrap items-baseline justify-between gap-x-3">
        <b>R2 Standard</b>
        <span className="font-medium">
          {count(cost.billableGB)} GB × {usd.format(cost.rateUSD)}/GB
        </span>
      </h3>
      <dl className="space-y-1.5">
        <div className="flex justify-between gap-3">
          <dt className="shrink-0 text-secondary">实际占用</dt>
          <dd
            className="text-right font-medium"
            title={count(cost.storedBytes) + " 字节"}
          >
            <span className="inline-block">
              {formatBytes(cost.storedBytes)}
            </span>{" "}
            <span className="inline-block whitespace-nowrap text-secondary">
              （
              {(cost.storedBytes / 1_000_000_000).toLocaleString("zh-CN", {
                maximumFractionDigits: 9,
              })}{" "}
              GB）
            </span>
          </dd>
        </div>
        {cost.reclaimableFiles > 0 && (
          <div className="flex justify-between gap-3">
            <dt className="shrink-0 text-secondary">其中待回收</dt>
            <dd className="text-right font-medium">
              {count(cost.reclaimableFiles)} 份 ·{" "}
              {formatBytes(cost.reclaimableBytes)}
            </dd>
          </div>
        )}
      </dl>
      <p className="text-[13px] leading-5 text-secondary">
        {cost.reclaimableFiles > 0 && "待回收文件释放前仍计费。"}
        按当前用量存满一个月估算，计费容量按 GB 向上取整（1 GB = 10 亿字节）。
        以美元计价，未扣除免费额度，不含请求费。实际费用以 Cloudflare 账单为准。
      </p>
    </section>
  );
}

function StorageBreakdown({ stats, cost }) {
  return (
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
            count(stats.replicas) + " 份 · " + formatBytes(stats.replicaBytes),
          ],
          [cost ? "R2 已关联副本" : "R2", formatBytes(stats.r2Bytes)],
          ["本地", formatBytes(stats.localBytes)],
        ].map(([label, value]) => (
          <div key={label} className="flex justify-between gap-3">
            <dt className="shrink-0 text-secondary">{label}</dt>
            <dd className="text-right font-medium wrap-anywhere">{value}</dd>
          </div>
        ))}
      </dl>
      <p className="text-[13px] leading-5 text-secondary">
        文件按内容去重，含头像和横幅。本地和 R2 各存一份时，副本占用分别计算。
      </p>
    </>
  );
}

export default function StorageUsage({ revision = 0, summary = false }) {
  const { admin } = useSession();
  const [refresh, setRefresh] = useState(0);
  const { data, error } = useResource(
    admin ? "/storage" : null,
    [revision, refresh],
    true,
  );
  if (!admin) return null;
  // Missing statistics must not turn into a misleading zero-byte count.
  const stats = [data?.bytes, data?.files].every(
    (n) => Number.isFinite(n) && n >= 0,
  )
    ? data
    : null;
  const cost = validEstimate(stats?.r2Cost) ? stats.r2Cost : null;
  if (summary)
    return (
      <section
        aria-label="归档存储"
        className="px-4 pt-3 pb-5 text-sm tabular-nums sm:px-6"
      >
        <div className="flex items-center justify-between">
          <h3 className="text-[17px] font-bold">归档存储</h3>
          <button
            type="button"
            aria-label="刷新存储统计"
            title="刷新存储统计"
            className={iconButton + " -mr-2"}
            disabled={!data && !error}
            onClick={() => setRefresh((n) => n + 1)}
          >
            <Icon icon="lucide:refresh-cw" size={17} />
          </button>
        </div>
        {stats ? (
          <>
            <div className="flex flex-wrap items-baseline gap-x-2">
              <strong
                className="text-[24px] font-extrabold"
                title={count(stats.bytes) + " 字节"}
              >
                {formatBytes(stats.bytes)}
              </strong>
              <span className="text-secondary">
                {count(stats.files)} 份文件
              </span>
            </div>
            <StorageBreakdown stats={stats} cost={cost} />
            {cost && <R2Estimate cost={cost} summary />}
          </>
        ) : (
          <p role="status" className="mt-1 text-secondary">
            {data || error ? "存储统计暂时不可用" : "正在统计存储空间…"}
          </p>
        )}
      </section>
    );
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
          <span className="ml-auto flex min-w-0 flex-wrap justify-end gap-x-4 gap-y-0.5 text-right text-secondary">
            {stats ? (
              <span>
                {count(stats.files)} 份文件 ·{" "}
                <b
                  className="whitespace-nowrap text-content"
                  title={count(stats.bytes) + " 字节"}
                >
                  {formatBytes(stats.bytes)}
                </b>
              </span>
            ) : error || data ? (
              "暂时不可用"
            ) : (
              "统计中…"
            )}
            {cost && (
              <span>
                R2 估算{" "}
                <b className="whitespace-nowrap text-content">
                  {usd.format(cost.monthlyUSD)}/月
                </b>
              </span>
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
              {cost && <R2Estimate cost={cost} />}
              <StorageBreakdown stats={stats} cost={cost} />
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
