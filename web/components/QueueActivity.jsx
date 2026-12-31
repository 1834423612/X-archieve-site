"use client";

import { useEffect, useState } from "react";
import { Value } from "./QueuePerformance";
import { isPeer, sourceName } from "./queue-sources.mjs";
import Icon from "./Icon";

const routeNames = {
  profile: "账号资料",
  status: "单帖",
  conversation: "评论",
  statuses: "帖子",
  replies: "帖子和回复",
  media: "媒体",
  articles: "文章",
};

const responseReasons = {
  upstream_5xx: "上游服务返回了 5xx",
  upstream_http: "上游返回了异常 HTTP 状态",
  upstream_network: "未能连接上游",
  upstream_non_json: "上游返回了非 JSON 内容",
  upstream_graphql: "上游 GraphQL 返回错误",
  upstream_shape: "上游返回的数据结构异常",
  empty_data: "上游未提供列表数据",
  guest_activation: "访客会话初始化失败",
};

function requestPath(r) {
  const route = r.route === "replies" ? "statuses" : r.route;
  const query = [
    r.count && "count=" + r.count,
    r.route === "replies" && "with_replies=true",
    r.pagination && "cursor=…",
    r.allowPartial && "partial=1",
  ]
    .filter(Boolean)
    .join("&");
  return (
    "GET /2/profile/" +
    (r.byId ? "id:…" : "…") +
    "/" +
    route +
    (query ? "?" + query : "")
  );
}

function failureLabel(error) {
  if (error === "timeout") return "请求超时";
  if (error === "network") return "网络异常";
  if (/^http_5\d{2}$/.test(error)) return "HTTP " + error.slice(5);
  return "请求失败";
}

function timeLabel(iso, now) {
  const d = new Date(iso);
  const date = new Date(now);
  const clock = d.toLocaleTimeString("zh-CN", { hour12: false });
  if (d.toDateString() === date.toDateString()) return clock;
  return (
    (date.getFullYear() === d.getFullYear() ? "" : d.getFullYear() + "/") +
    (d.getMonth() + 1) +
    "/" +
    d.getDate() +
    " " +
    clock
  );
}

function Deadline({ until, relative = false }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!relative) return;
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [relative]);
  const seconds = Math.ceil((Date.parse(until) - now) / 1000);
  const showWait = relative && seconds > 0 && seconds < 3600;
  const wait =
    seconds < 60
      ? seconds + " 秒后"
      : "约 " + Math.ceil(seconds / 60) + " 分钟后";
  return (
    <time
      className="whitespace-nowrap tabular-nums"
      dateTime={until}
      title={new Date(until).toLocaleString("zh-CN", { hour12: false })}
    >
      {timeLabel(until, now)}
      {showWait && (
        <span className="hidden font-normal text-secondary sm:inline">
          {" "}
          （{wait}）
        </span>
      )}
    </time>
  );
}

export function TimelineRequests({ rows }) {
  if (!rows?.length) return null;
  const failed = rows.filter(
    (r) =>
      r.http >= 400 ||
      r.code >= 400 ||
      r.limitSignal ||
      (r.reason && !r.supplement),
  ).length;
  const partial = rows.filter((r) => r.supplement).length;
  return (
    <details className="group/log border-b border-line text-[13px] leading-5 text-secondary">
      <summary className="flex min-h-11 list-none items-center gap-2 px-4 hover:bg-hover">
        <Icon icon="lucide:activity" size={16} />
        <span className="font-medium text-content">
          匿名列表 · <span>请求记录</span>
        </span>
        <span className="ml-auto tabular-nums">
          最近 {rows.length} 次 ·{" "}
          {failed
            ? failed + " 次异常"
            : partial
              ? partial + " 次补抓"
              : "全部正常"}
        </span>
        <Icon
          icon="lucide:chevron-down"
          size={15}
          className="motion-safe:transition-transform group-open/log:rotate-180"
        />
      </summary>
      <p className="px-4 pb-2">
        仅显示本次服务启动后的官方和自建匿名列表请求。小号池见「来源表现」。不含账号和分页令牌。
      </p>
      <div
        className="max-h-72 divide-y divide-line overflow-y-auto overscroll-contain px-4 tabular-nums"
        tabIndex={0}
        role="region"
        aria-label="最近的公开列表请求"
      >
        {rows.map((r, index) => (
          <div key={r.at + index} className="py-2">
            <div className="flex flex-wrap items-baseline gap-x-2">
              <time dateTime={r.at}>
                {new Date(r.at).toLocaleTimeString("zh-CN", { hour12: false })}
              </time>
              <span className="font-medium text-content">
                {sourceName(r.source)} ·{" "}
                {routeNames[r.route]} · {r.pagination ? "翻页" : "首页"}
              </span>
              <span className="ml-auto">{r.elapsedMs} ms</span>
            </div>
            <code className="block text-xs leading-5 [overflow-wrap:anywhere]">
              {requestPath(r)}
            </code>
            {r.reason && (
              <p className="text-content [overflow-wrap:anywhere]">
                {r.supplement && "首选列表 · "}
                {responseReasons[r.reason]}
                {r.upstreamMethod && " · " + r.upstreamMethod}
                {r.upstreamStatus && " · 上游 HTTP " + r.upstreamStatus}
              </p>
            )}
            {r.supplement && (
              <p className="text-link">
                已从{routeNames[r.supplement]}列表补抓，覆盖不完整
              </p>
            )}
            <div className="flex flex-wrap gap-x-2">
              <b
                className={
                  r.http >= 400 || r.code >= 400
                    ? "text-danger"
                    : "text-content"
                }
              >
                HTTP {r.http}
              </b>
              {r.code != null && r.code !== r.http && (
                <span>业务码 {r.code}</span>
              )}
              <span>
                {r.results == null ? "无结果字段" : r.results + " 条"}
              </span>
              <span>{r.hasNext ? "有下一页" : "无下一页游标"}</span>
              <span>
                {r.limitSignal ? "收到限流或等待提示" : "未收到限流提示"}
              </span>
            </div>
          </div>
        ))}
      </div>
    </details>
  );
}

function sourceAppearance({ disabled, until, pool, count, waiting }) {
  if (disabled) return ["未启用", "border border-secondary"];
  if (until) return [pool ? "冷却" : "限流", "bg-amber-500"];
  if (count) return ["抓取中 " + count, "bg-accent"];
  if (waiting) return ["部分接口等待", "bg-secondary/60"];
  return pool ? ["就绪", "bg-emerald-600"] : ["待命", "bg-secondary/60"];
}

function SourceState(props) {
  const { label, pool, disabled, until, work, live } = props;
  const [summary, dot] = sourceAppearance(props);
  if (live) {
    const topic = work?.handle
      ? "@" + work.handle
      : work?.mode === "status"
        ? "单帖任务"
        : "列表任务";
    const status = work
      ? "抓取中" + (props.count > 1 ? " " + props.count : "")
      : props.waiting && !until && !disabled
        ? "部分等待"
        : summary;
    return (
      <div className="min-w-0 text-center tabular-nums">
        <div className="flex items-center justify-center gap-1 font-medium">
          <span
            className={
              "size-2 shrink-0 rounded-full motion-safe:transition-colors " +
              (work ? "bg-accent" : dot)
            }
          />
          {label} · {status}
        </div>
        <div className="flex min-w-0 justify-center gap-1 text-secondary">
          {work ? (
            <>
              <span title={topic} className="truncate">
                {topic}
              </span>
              {work.pages > 0 && (
                <span className="shrink-0">
                  <Value>{work.pages}</Value> 页
                </span>
              )}
            </>
          ) : until && !disabled ? (
            <Deadline until={until} />
          ) : disabled ? (
            "—"
          ) : props.waiting ? (
            "其余可用"
          ) : (
            "暂无任务"
          )}
        </div>
      </div>
    );
  }
  return (
    <div className="flex min-w-0 flex-wrap items-baseline justify-center gap-x-1 tabular-nums">
      <span
        className={
          "inline-flex items-center gap-1 text-balance font-medium sm:gap-1.5 " +
          (disabled ? "text-secondary" : "text-content")
        }
      >
        <span className={"size-2 shrink-0 rounded-full " + dot} />
        {label} · {summary}
      </span>
      {until && !disabled && (
        <span className="flex flex-wrap gap-x-1 text-secondary">
          <span>{pool ? "最早恢复" : "最早自动探测"}</span>
          <Deadline until={until} />
        </span>
      )}
    </div>
  );
}

export function Cooldowns({
  until,
  routes,
  dualSource,
  mirrorUntil,
  poolEnabled,
  poolUntil,
  runningSources,
  currentWork,
  peerSources = {},
  officialEnabled = true,
}) {
  const peers = Object.keys(peerSources).filter(isPeer).sort();
  if (until && !dualSource && poolEnabled == null && !peers.length)
    return (
      <div
        role="status"
        className="flex items-start gap-3 border-b border-line bg-amber-500/[0.07] px-4 py-3 text-[13px] leading-5"
      >
        <Icon
          icon="lucide:pause-circle"
          size={18}
          className="mt-0.5 shrink-0 text-amber-700 [[data-theme=dark]_&]:text-amber-400"
        />
        <div>
          <p className="flex flex-wrap gap-x-2">
            <strong className="text-sm">全局限流等待</strong>
            <span>
              最早 <Deadline until={until} /> 自动探测
            </span>
          </p>
          <p className="mt-1 text-secondary">
            上游发出了限流或等待信号，本站已暂停官方来源的请求。恢复后会继续抓取，无需手动重试。已存内容仍可阅读。
          </p>
        </div>
      </div>
    );
  const future = (routes ?? []).filter((r) => Date.parse(r.until) > Date.now());
  const poolWaits = future.filter((r) => r.source === "pool");
  const active = future
    .filter((r) => r.source !== "pool")
    .map((r) => {
      const limit = isPeer(r.source)
        ? peerSources[r.source]?.until
        : r.source === "mirror" ? mirrorUntil : until;
      return Date.parse(limit) > Date.parse(r.until)
        ? { ...r, until: limit }
        : r;
    })
    .sort((a, b) => Date.parse(a.until) - Date.parse(b.until));
  const hasPool = poolEnabled != null;
  const deadlines = officialEnabled ? [until] : [];
  peers.forEach((key) => deadlines.push(peerSources[key]?.until));
  if (dualSource) deadlines.push(mirrorUntil);
  if (poolEnabled) deadlines.push(poolUntil);
  const cooling = deadlines.filter(Boolean).length;
  const available = deadlines.length - cooling;
  const sources = (dualSource || hasPool || peers.length > 0) && (
    <div
      role="group"
      aria-label="公开来源状态"
      className={
        "grid gap-x-1 gap-y-1.5 border-b border-line px-3 py-2.5 text-[12px] leading-5 sm:px-4 sm:text-[13px] " +
        (peers.length
          ? "max-h-64 grid-cols-2 overflow-y-auto sm:grid-cols-3"
          : dualSource && hasPool ? "grid-cols-3" : "grid-cols-2")
      }
    >
      <SourceState
        label="官方"
        disabled={!officialEnabled}
        live={!!currentWork}
        work={currentWork?.official}
        count={runningSources?.official}
        until={until}
        waiting={active.some((r) => r.source === "official")}
      />
      {dualSource && (
        <SourceState
          label="自建"
          live={!!currentWork}
          work={currentWork?.mirror}
          count={runningSources?.mirror}
          until={mirrorUntil}
          waiting={active.some((r) => r.source === "mirror")}
        />
      )}
      {hasPool && (
        <div className="min-w-0">
          <SourceState
            label="小号池"
            live={!!currentWork}
            work={currentWork?.pool}
            pool
            disabled={!poolEnabled}
            count={runningSources?.pool}
            until={poolUntil}
            waiting={poolWaits.length > 0}
          />
        </div>
      )}
      {peers.map((key) => (
        <SourceState
          key={key}
          label={sourceName(key)}
          live={!!currentWork}
          work={currentWork?.[key]}
          count={runningSources?.[key]}
          until={peerSources[key].until}
          waiting={active.some((r) => r.source === key)}
        />
      ))}
      {poolEnabled && !poolUntil && poolWaits.length > 0 && (
        <ul aria-label="小号池接口等待" className="col-span-full mt-1 border-t border-line pt-1.5 text-secondary">
          {poolWaits.map((gate) => (
            <li key={gate.route} className="flex flex-wrap items-baseline justify-between gap-x-2">
              <span className="font-medium text-content">
                {routeNames[gate.route] ?? "列表"}{gate.pacing ? "按剩余额度调速" : "额度已用完"}
              </span>
              <span>最早 <Deadline until={gate.until} /> 继续</span>
            </li>
          ))}
        </ul>
      )}
      {cooling > 0 && (
        <p className="col-span-full text-secondary" role="status">
          {available === 0
            ? "已启用的来源都在等待恢复。"
            : available === 1
              ? "另一来源仍可抓取符合条件的公开内容。"
              : "其他来源仍可抓取符合条件的公开内容。"}
          无需手动重试，已存内容仍可阅读。
        </p>
      )}
    </div>
  );
  if (!active.length) return sources || null;
  return (
    <>
      {sources}
      <RouteWaits active={active} limited={cooling > 0} />
    </>
  );
}

function RouteWaits({ active, limited }) {
  // A probe's deadline is its lease expiry, not a scheduled request.
  const next = active.find((r) => !r.probing)?.until;
  return (
    <details className="group/cooling border-b border-line text-[13px] leading-5 text-secondary">
      <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 px-4 hover:bg-hover">
        <Icon
          icon="lucide:timer"
          size={17}
          className="shrink-0 text-amber-700 [[data-theme=dark]_&]:text-amber-400"
        />
        <span className="min-w-0 flex-1">
          <b className="font-semibold text-content">
            本站暂缓 {active.length} 类请求
          </b>
        </span>
        <span className="text-right">
          {next ? (
            <>
              最早探测{" "}
              <span className="font-medium text-content">
                <Deadline until={next} relative />
              </span>
            </>
          ) : (
            "探测中"
          )}
        </span>
        <Icon
          icon="lucide:chevron-down"
          size={16}
          className="shrink-0 motion-safe:transition-transform group-open/cooling:rotate-180"
        />
      </summary>
      <div className="px-4 pb-3">
        <p>
          {limited
            ? "多账号请求失败，探测时间已计入来源限流。"
            : "多账号请求失败，其他接口继续工作。"}
          多个账号访问同一类列表时连续失败，等待时间由本站设置。
          {limited
            ? "若来源仍限流，将等限流解除后再探测。"
            : "当前未收到上游全局限流信号。"}
          首页和翻页分别计时，等待不消耗重试次数，已存内容不变。
        </p>
        <dl className="mt-2 divide-y divide-line">
          {active.map(
            ({
              source,
              route,
              pagination,
              until,
              probing,
              lastError,
              level,
            }) => (
              <div
                key={[source, route, pagination].join("-")}
                className="flex flex-wrap items-baseline justify-between gap-x-3 py-2"
              >
                <dt>
                  <span className="block font-medium text-content">
                    {sourceName(source)} ·{" "}
                    {routeNames[route] ?? "时间线"} ·{" "}
                    {pagination ? "翻页" : "首页"}
                  </span>
                  {failureLabel(lastError)}
                  {level > 1 && !probing && " · 等待已延长"}
                </dt>
                <dd className="ml-auto text-right">
                  {probing ? (
                    <span className="text-link">探测中</span>
                  ) : (
                    <>
                      预计探测
                      <span className="block font-medium text-content">
                        <Deadline until={until} />
                      </span>
                    </>
                  )}
                </dd>
              </div>
            ),
          )}
        </dl>
        <p>
          到时会先尝试一次请求，成功后恢复调度。实际执行时间还取决于队列顺序。
        </p>
      </div>
    </details>
  );
}

function QueueNote({ activity, until, retrying }) {
  const {
    running,
    queued,
    retrying: retryCount,
    nextQueuedAt,
    nextRetryAt,
  } = activity;
  if (until) return <>等待来源恢复，系统会保留当前进度。</>;
  if (retrying && !retryCount) return null;
  if (retrying || (retryCount && !queued && !running)) {
    return (
      <>
        {Date.parse(nextRetryAt) > Date.now() ? (
          <>
            最早 <Deadline until={nextRetryAt} /> 自动重试。
          </>
        ) : (
          "已到重试时间，正等待空闲位置。"
        )}
        无需手动重试。
      </>
    );
  }
  if (!running && queued + retryCount > 0) {
    const next = [nextQueuedAt, nextRetryAt]
      .filter(Boolean)
      .sort((a, b) => Date.parse(a) - Date.parse(b))[0];
    if (Date.parse(next) > Date.now())
      return (
        <>
          任务按计划等待，最早 <Deadline until={next} /> 继续。
        </>
      );
    return <>任务正在排队，轮到后会自动开始。</>;
  }
  if (retryCount) return <>上次未成功的任务会稍后自动重试，不影响当前抓取。</>;
  if (running) return <>抓取完成后，图片和视频会进入下载队列。</>;
  return <>当前没有进行中的公开抓取。</>;
}

function LiveActivity({ data, filter, select, until, opening }) {
  const a = data.activity;
  const b = data.breakdown;
  const total = a.running + a.retrying + a.queued;
  const diff = total - (opening?.total ?? total);
  const change =
    diff === 0
      ? "与打开时持平"
      : "比打开时" + (diff > 0 ? "多 " : "少 ") + Math.abs(diff) + " 项";
  const options = [
    [
      "running",
      "抓取中",
      a.running,
      a.running
        ? Object.values(data.runningSources ?? {}).filter((n) => n > 0).length +
          " 个来源在用"
        : a.queued + a.retrying
          ? "等待调度"
          : "空闲",
    ],
    [
      "queued",
      "排队中",
      a.queued,
      <>
        首次 {b.fresh} · {b.otherQueued ? "其余 " + (a.queued - b.fresh) : "续抓 " + b.continuing}
      </>,
    ],
    [
      "retry",
      "等待重试",
      a.retrying,
      b.retryCooling ? "接口等待 " + b.retryCooling : "到期 " + b.retryDue,
    ],
  ];
  return (
    <div
      role="group"
      aria-label="公开抓取进度"
      className="border-b border-line tabular-nums"
    >
      <div className="grid grid-cols-[.91fr_1.12fr_1fr] divide-x divide-line py-2 sm:grid-cols-3">
        {options.map(([key, label, n, description]) => (
          <button
            type="button"
            key={key}
            aria-label={
              (key === "retry" ? "自动重试" : "查看" + label) +
              " " +
              n +
              " 项，" +
              (filter === key ? "显示全部" : "仅看" + label + "的任务")
            }
            aria-pressed={filter === key}
            onClick={() => select(key)}
            className="flex min-h-15 flex-col items-center justify-center gap-0.5 px-0.5 py-1 hover:bg-hover aria-pressed:bg-accent/10 aria-pressed:text-link motion-safe:transition-colors"
          >
            <span className="flex items-center gap-1 text-[13px] font-medium sm:text-sm">
              <b
                className={
                  "text-xl leading-7 font-extrabold sm:text-[22px] " +
                  (key === "running" && n ? "text-link" : "")
                }
              >
                <Value>{n}</Value>
              </b>{" "}
              {label}
            </span>
            <span className="text-[12px] leading-5 text-secondary sm:text-[13px]">
              {description}
            </span>
          </button>
        ))}
      </div>
      {(b.first > 0 || filter === "first") && (
        <button
          type="button"
          aria-pressed={filter === "first"}
          onClick={() => select("first")}
          className="flex min-h-11 w-full items-center gap-2 border-t border-line px-4 py-2 text-start text-[13px] hover:bg-hover aria-pressed:bg-accent/10 motion-safe:transition-colors"
        >
          <Icon icon="lucide:arrow-up-circle" size={17} className="shrink-0 text-link" />
          <span className="font-bold">首次抓取</span>
          <span className="text-secondary">{b.first ?? 0} 项</span>
          <span className="ms-auto text-link">
            {filter === "first" ? "显示全部" : "查看进度"}
          </span>
          <Icon icon={filter === "first" ? "lucide:x" : "lucide:chevron-right"} size={16} />
        </button>
      )}
      <details className="group/why text-[13px] leading-5 text-secondary">
        <summary className="flex min-h-9 list-none items-center gap-1 px-4 hover:bg-hover">
          <span className="flex flex-1 flex-wrap gap-x-1.5">
            {until ? (
              "正在等来源恢复"
            ) : (
              <>
                <span>
                  队列共 <Value>{total}</Value> 项
                </span>
                <span>· {change}</span>
              </>
            )}
          </span>
          <span className="text-link">队列明细</span>
          <Icon
            icon="lucide:chevron-down"
            size={14}
            className="motion-safe:transition-transform group-open/why:rotate-180"
          />
        </summary>
        <div className="space-y-2 px-4 pt-1 pb-3">
          {opening && (
            <p>
              打开时共 {opening.total} 项，抓取 {opening.running}、排队{" "}
              {opening.queued}、重试 {opening.retrying}
              。转为待补齐或暂停后会移出队列。
            </p>
          )}
          <table
            className="w-full text-right tabular-nums"
            aria-label="等待原因"
          >
            <thead>
              <tr>
                {["当前状态", "接口等待", "到期等调度", "未到时间"].map((h) => (
                  <th
                    scope="col"
                    className="pb-1 font-normal first:text-left"
                    key={h}
                  >
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-line border-y border-line text-content">
              <tr>
                <th scope="row" className="py-1.5 text-left">
                  排队中
                </th>
                <td>{b.queuedCooling}</td>
                <td>{b.queuedDue}</td>
                <td>{Math.max(0, a.queued - b.queuedCooling - b.queuedDue)}</td>
              </tr>
              <tr>
                <th scope="row" className="py-1.5 text-left">
                  等待重试
                </th>
                <td>{b.retryCooling}</td>
                <td>{b.retryDue}</td>
                <td>{b.retryScheduled}</td>
              </tr>
            </tbody>
          </table>
          {b.first != null && (
            <p>
              排队中有首次 {b.fresh} 项、续抓 {b.continuing} 项、其他 {b.otherQueued} 项。
              首次抓取包含正在抓取、排队和重试的新账号首屏或单帖，后续翻页与评论补抓另计。
            </p>
          )}
          <p>等待时间按原来源计算。其他来源可接手符合条件的任务，同一账号依次执行。</p>
          <p>
            排队和重试中，{b.accounts} 个账号有 {b.timelines} 项列表任务（含{" "}
            {b.history} 项历史补抓），另有 {b.replies} 项评论补查。
          </p>
          <p>
            每 {data.pageBudget} 页轮转一次，空闲时按正常间隔续抓。
            {data.poolEnabled &&
              "小号池逐页保存进度，切换任务后会从自己的断点续抓。"}
            点击「抓取中」查看正在执行的任务。
          </p>
        </div>
      </details>
    </div>
  );
}

export function QueueActivity({
  data,
  opening,
  retrying,
  toggle,
  until,
  filter,
  select,
}) {
  const a = data.activity;
  if (a && data.breakdown)
    return (
      <LiveActivity
        data={data}
        filter={filter}
        select={select}
        until={until}
        opening={opening}
      />
    );
  if (!a)
    return retrying || data.retryCount > 0 ? (
      <button
        type="button"
        aria-pressed={retrying}
        onClick={toggle}
        className="flex min-h-11 w-full items-center gap-2 border-b border-line px-4 text-sm text-link hover:bg-hover"
      >
        <Icon icon="lucide:clock" size={16} />
        自动重试 {data.retryCount} 项
        <span className="ml-auto">{retrying ? "显示全部" : "只看重试"}</span>
      </button>
    ) : null;
  const metric =
    "flex min-w-0 items-center justify-center gap-x-1.5 text-[13px] text-secondary sm:text-sm";
  const count = "text-[17px] font-bold leading-6 tabular-nums";
  const usable = a.retrying > 0 || retrying;
  return (
    <div
      className="border-b border-line px-2 pb-2.5 pt-1 sm:px-3"
      role="group"
      aria-label="公开抓取进度"
    >
      <div className="grid grid-cols-[1fr_1fr_1.3fr] items-center sm:grid-cols-3">
        <div className={metric + " border-r border-line"}>
          <b className={count + (a.running ? " text-link" : " text-content")}>
            {a.running}
          </b>{" "}
          抓取中
        </div>
        <div className={metric + " border-r border-line"}>
          <b className={count + " text-content"}>{a.queued}</b> 排队中
        </div>
        <button
          type="button"
          className={
            metric +
            " min-h-11 rounded-full enabled:hover:bg-hover aria-pressed:bg-accent/10 enabled:text-link"
          }
          aria-label={
            "自动重试 " +
            a.retrying +
            " 项，" +
            (retrying ? "显示全部" : "仅看等待重试的任务")
          }
          aria-pressed={retrying}
          disabled={!usable}
          onClick={toggle}
        >
          <b className={count}>{a.retrying}</b> 等待重试
          {usable && (
            <Icon
              icon={retrying ? "lucide:x" : "lucide:chevron-right"}
              size={15}
              className="shrink-0"
            />
          )}
        </button>
      </div>
      <p className="px-2 text-center text-[13px] leading-5 text-secondary">
        <QueueNote activity={a} until={until} retrying={retrying} />
      </p>
    </div>
  );
}
