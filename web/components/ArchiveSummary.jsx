"use client";

import { ArchiveDialog } from "./ArchiveDialog";
import { useSession } from "./SessionGate";
import { ErrorBox, Loading } from "./Shared";
import StorageUsage from "./StorageUsage";

const valid = (value) => Number.isSafeInteger(value) && value >= 0;
const number = (value) => (valid(value) ? value.toLocaleString("zh-CN") : "—");

function Counts({ data }) {
  const { verifiedMedia: verified, discoveredMedia: total } = data;
  const known = valid(total) && valid(verified) && verified <= total;
  const progress = known && total > 0;
  const percent = progress ? (verified / total) * 100 : null;
  return (
    <>
      <dl className="grid grid-cols-2 divide-x divide-line">
        {[
          ["归档帖子", data.posts],
          ["归档作者", data.accounts],
        ].map(([label, value]) => (
          <div key={label} className="px-4 sm:px-6">
            <dt className="text-sm text-secondary">{label}</dt>
            <dd className="mt-1 text-[clamp(22px,6vw,30px)] leading-tight font-extrabold wrap-anywhere">
              {number(value)}
            </dd>
          </div>
        ))}
      </dl>
      <div className="mt-5 px-4 sm:px-6">
        <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 text-sm">
          <h3 className="text-[15px] font-bold">已校验媒体</h3>
          <span className="text-secondary">
            <b className="text-content">{number(verified)}</b> / {number(total)}
            {progress && (
              <b className="ml-3 text-content">
                {Math.floor(percent * 10) / 10}%
              </b>
            )}
          </span>
        </div>
        {progress ? (
          <div
            role="progressbar"
            aria-label="媒体校验进度"
            aria-valuemin={0}
            aria-valuenow={verified}
            aria-valuemax={total}
            className="mt-2.5 h-1.5 overflow-hidden rounded-full bg-line"
          >
            <div
              className="h-full rounded-full bg-accent motion-safe:transition-[width]"
              style={{ width: percent + "%" }}
            />
          </div>
        ) : (
          <p className="mt-1.5 text-sm text-secondary">
            {known ? "暂无媒体" : "校验进度暂不可用"}
          </p>
        )}
      </div>
    </>
  );
}

export default function Summary({ status, retry, close, revision }) {
  const { admin } = useSession();
  if (!admin) return null;
  return (
    <ArchiveDialog name="归档统计" close={close}>
      <section
        aria-label="归档概况"
        className="border-b border-line py-5 tabular-nums"
      >
        {status?.error ? (
          <div className="px-4 sm:px-6">
            <ErrorBox text="暂时无法读取归档数量。" retry={retry} />
          </div>
        ) : status?.data ? (
          <Counts data={status.data} />
        ) : (
          <Loading />
        )}
      </section>
      <StorageUsage summary revision={revision} />
    </ArchiveDialog>
  );
}
