# FxEmbed 时间线故障核对

这次核对使用备份站正在处理的公开任务和一个独立的公开对照样本。没有读取个人会话，没有把对照样本加入存档。以下时间为 UTC。

## 官方接口的现场记录

2026-12-27 20:12:57 至 20:27:32，收到 45 次来自 `api.fxtwitter.com` 的时间线 HTTP 500。此处统计的是失败请求次数，同一目标可能出现多次，没有用这个数字估算整体失败率。

| 公开 GET 请求，账号与游标已省略 | 首屏 500 | 翻页 500 |
| --- | ---: | ---: |
| `/2/profile/id:…/statuses?count=20&with_replies=true` | 5 | 34 |
| `/2/profile/id:…/statuses?count=20` | 3 | 3 |

上述请求均返回业务码 500，`results` 为长度 0 的数组，没有可继续使用的 `cursor.bottom`，未检测到明确限流或等待信号。翻页时另带 `cursor`。20:27:34 和 20:27:35 同一带回复接口的另外两次翻页成功，各返回 20 条和 12 条记录，均有下一页。

[FxEmbed 的公开时间线参数](https://docs.fxembed.com/api/twitter/operations/2profilehandlestatuses/)允许用 `with_replies` 包含本人回复。[Issue #2850](https://github.com/FxEmbed/FxEmbed/issues/2850) 及[后续反馈](https://github.com/FxEmbed/FxEmbed/issues/2850#issuecomment-8004748338)也报告了间歇性故障。参考了 [PR #2668](https://github.com/FxEmbed/FxEmbed/pull/2668) 的错误区分和 [PR #2669](https://github.com/FxEmbed/FxEmbed/pull/2669) 的会话翻页处理。检查时两者均未合并。上游主线 `b8622ae` 没有针对该故障的运行时代码更新。

`profileStatusesAPI` 会尝试同类查询。普通列表使用 `ProfileTimeline` 和 `UserTweets`，带回复列表使用 `ProfileWithRepliesTimeline` 和 `UserTweetsAndReplies`。所有候选失败时，原实现可能只给出统一的空 500。客户端看到的空 500 不能确定内部失败的具体原因，也不能作为用户被封禁或帖子已删除的证据。

## 自建匿名实例的对照

同一公开数字 ID，`count=20`，无翻页参数。数字取响应中的原始列表长度，不含阅读器补充的引用上下文。自建实例在 `86d00ce` 验证普通列表，发布 `1b486bb` 后再次验证细分错误和补抓。

| 时间 | 请求 | 外层 HTTP | 观测到的一次上游失败 | 条数 | 下一页 |
| --- | --- | ---: | --- | ---: | --- |
| 20:33:22 | 普通帖子，允许部分结果 | 200 | 未触发补抓 | 100 | 无 |
| 20:39:07 | 带回复，关闭补抓 | 500 | ProfileWithRepliesTimeline 404 | 0 | 无 |
| 20:39:20 | 媒体，允许部分结果 | 200 | UserMedia 404 | 12 | 无 |
| 20:39:40 | 带回复，允许部分结果 | 200 | ProfileWithRepliesTimeline 404 | 20 | 无 |

后两次均从普通列表筛选，响应标注 `partial=true`、`source_route=statuses`。带回复补抓返回的 20 条作者 ID 均与指定目标一致。普通列表实际返回条数超过请求数量，且没有下一页，因此不能按返回条数推算完整度。

`upstream_method` 和 `upstream_status` 只记录一个可识别的失败方法及其 HTTP 状态，不能说明其他候选的失败原因。上述 404 发生在自建实例向上游请求指定列表时。仅凭该结果还无法判断接口是否已变更，或匿名访问能力是否受限。官方实例内部的查询细节也无法由自建样本反推。

## 后续查看

1. 在「抓取管理 → 请求记录」区分首屏和翻页，先看来源，再看 HTTP、业务码、条数与下一页。
2. 限流或等待信号触发全局暂停。单纯的空 500 可换用其他可用列表，保留原分页断点。自建补抓仅使用本实例，只有调用者显式选择 `fallback=fxembed` 才允许 Worker 代查官方。
3. 「待补齐」列出有缺口的记录。补查启动后转入「未完成」。补查时只比较同一个列表的分页进度，已经归档的评论仍可用于识别本轮是否到达新的一页。
4. 「需登录」管理个人授权。当前授权内可自动复查，已结束的授权不会被公开补抓流程重新启用。
