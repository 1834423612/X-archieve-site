# X Archive 媒体采集 Worker v1.0

直接使用本站现有的 `R2_BUCKET`，无需另建桶。“私有”指关闭存储桶的公开访问。Worker 通过 `MEDIA` 绑定写文件，访问者通过本站授权后查看。这个目录包含采集 Worker 的完整源码、配置模板、测试和打包脚本，跟随主仓库维护。后端接入代码位于 `worker/edge_media.py`。

如果已经部署，日常更新见下方“更新已有 Worker”。首次使用可以直接粘贴发布包里的 `worker.js`，也可从源码部署。

**流量路径**　X CDN → Cloudflare Worker → 私有 R2。服务器依旧抓取帖子和资料，给 Worker 发送媒体地址，接收小型 JSON 回执，并对新对象发 S3 HEAD 请求。离线包可使用同一 Worker 在桶内组装媒体，详见[云端离线包](../../docs/cloud-exports.md)。浏览器预览、代理下载、导入和备份是其他路径。本站默认授权后通过预签名链接[直读私有 R2](../../README.md#私有媒体域名)。预览和采集可独立配置。

**请求用量**　更新 Worker 和后端依赖后，每条下载队列会尝试用一条经过认证的 WebSocket 串行处理最多 6 张图片，最长复用 90 秒。每张图仍要暂存、按哈希去重并发布或清理，只传控制消息和回执。按 [Cloudflare 的请求计费规则](https://developers.cloudflare.com/workers/platform/pricing/)，建立连接计一次请求，连接内的消息不另计 Worker 请求。R2 操作仍单独计量。视频和重试走 HTTP。旧版 Worker 不支持升级时自动回退到 HTTP，15 分钟后再尝试建连。如需停用长连接，在后端配置 `ARCHIVE_MEDIA_CHANNEL=0` 并重启。

## 在 Cloudflare 面板部署

1. 打开 **R2 对象存储**，找到本站的私有桶。保持公开访问关闭。进入设置，在[对象生命周期规则](https://developers.cloudflare.com/r2/buckets/object-lifecycles/)中为 `__xmedia_tmp/` 和 `offline-packages/` 分别设置 1 天后删除对象并中止未完成的分片上传。保留全桶原有的分片中止规则。保存前检查前缀，**留空会影响整个桶，切勿对 `objects/` 设置过期清理**。
2. 打开 **Workers 和 Pages**，新建一个独立 Worker，例如 `xarchive-ingest`，先部署默认模板。在设置中添加[兼容性标记](https://developers.cloudflare.com/workers/runtime-apis/nodejs/) `nodejs_compat`，兼容日期按 `wrangler.jsonc` 设置为 `2026-12-28`。
3. 按下表添加一个 R2 绑定、两个变量和一个[加密密钥](https://developers.cloudflare.com/workers/configuration/secrets/)。在密码管理器中生成独立的 64 位随机十六进制字符串作为密钥。也可以在可信的本机终端用 `openssl rand -hex 32` 生成，勿把结果贴进聊天或代码。
4. 编辑代码，全选替换为 ZIP 中 `worker.js` 的完整内容，保存并部署。复制 Worker 的 HTTPS 根地址。不要用原先签名读取服务的地址。浏览器直接打开没有授权的地址时，收到 401 是正常现象。

| Cloudflare 设置位置 | 名称 | 值 |
| --- | --- | --- |
| 绑定 → R2 存储桶 | `MEDIA` | 选择本站正在使用的私有桶 |
| 变量和密钥 → 文本 | `BUCKET_NAME` | 与后端 `R2_BUCKET` 完全一致的桶名 |
| 变量和密钥 → 文本 | `MAX_MIB` | `1024`，可设 1 到 4096，实际取后端与 Worker 上限的较小值 |
| 变量和密钥 → 密钥 | `API_TOKEN` | 刚才生成的随机值 |

已通过自动化配置的实例可能只有 `API_TOKEN_SHA256` 密钥，值为后端随机令牌的 SHA-256 小写十六进制摘要。它优先于 `API_TOKEN`。更新时保留原密钥，后端继续使用令牌原文。手动部署时按上表只设 `API_TOKEN` 即可。

Worker 不需要数据库地址、R2 的 S3 密钥、X 登录凭据、D1 或 Cloudflare Queues。媒体 URL 可能含有临时查询参数，按私密信息处理。只接入自己控制的 Worker，关闭请求正文和授权头日志。

## 在宝塔接入本站

打开 **文件**，编辑 `/www/wwwroot/xarchive/.env`。保留原来的 `DATABASE_URL`、`R2_ACCOUNT_ID`、`R2_BUCKET`、`R2_ACCESS_KEY_ID` 和 `R2_SECRET_ACCESS_KEY`。同名设置直接修改，避免重复。只使用本地磁盘的站点需要先配置这四个 R2 值，保留已有媒体目录。

```dotenv
ARCHIVE_STORAGE=r2
ARCHIVE_MEDIA_WORKER_URL=https://ingest.example.org
ARCHIVE_MEDIA_WORKER_TOKEN=替换成上面生成的同一个密钥
ARCHIVE_MEDIA_WORKERS=4
```

后端默认允许单个视频 1 GiB、单图 512 MiB，抓取和恢复备份时共用限制。旧 Worker 的 `MAX_MIB` 如仍为 512，可在现有 Worker 中只修改这个文本变量并部署。文件超过上限时任务会暂停，确认两端限制后再针对该文件重试。自定义 `ARCHIVE_MAX_MEDIA_BYTES` 会同时覆盖两种默认值，单位为字节。账号导入的 ZIP 附件限制独立。

将示例域名换成上一步复制的地址，不带路径、端口、查询串或 `/v1`。启用 R2 和 Worker 时，`ARCHIVE_MEDIA_WORKERS` 可设为 1 到 40，建议从 4 开始。修改上限后重启后端。积压较多时可逐步调高，同时观察每分钟成功数和失败数。0 表示与主抓取任务串行执行。本地下载上限仍为 4。

后台从最多 4 路开始，成功后逐步增加，遇到限流会暂停领新任务并降低并发，队列空闲时仅保留一路轮询。暂存媒体期间释放数据库连接。每个后端服务连接池最多使用 `12 + min(18, 下载并发上限)` 个 PostgreSQL 连接，部署时还要给其他站点、维护和独立命令留余量。

在宝塔终端执行以下两行。若使用面板独立的 Python 虚拟环境，先激活该环境。

```sh
cd /www/wwwroot/xarchive
./scripts/run --check-media-worker
```

这一步写入随机 32 字节的临时对象，经本站的 S3 客户端核对 ETag 和长度，然后请求清理。它不联系 X，不启动网站，不运行数据库迁移。看到“媒体 Worker 与 R2 桶核验通过”后，重启宝塔中运行本站后端的 Python 项目。前端如果也更新了，照常构建并重启 Node 项目。仅改采集配置无需重新构建前端。用 `scripts/run` 启动的开发服务会在 `.env` 变化后排空当前任务，重新读取采集地址和令牌。若已从进程环境传入任意一项，请在进程环境中配置完整的一对并重启服务。

用一条允许归档、尚未保存的图片帖和一条 MP4 帖验证。检查站内状态、预览和 Worker 调用记录。已有相同哈希时，队列会直接复用有效副本。临时数据在正常情况下随即清理，断网或进程中断时由桶生命周期兜底。

运行 `./scripts/run --audit-r2` 可只读核对归档，`workerTemporary` 是扫描前已存在的采集临时对象。如果持续增加，请检查临时前缀的生命周期规则和 Worker 日志。

### 按设备设置直连补下载

默认关闭。希望服务器只走 Worker 时，保留完整的 Worker 地址和令牌，并保持补下载关闭。Worker 返回的是临时标识和最终对象回执。网站核对入库后，才按当前用户权限提供媒体地址。

仅当同一任务连续两次收到 Cloudflare 1102，才允许已开启的设备尝试直连。凭据错误、限流、上游拒绝、文件超限、回执不符都不会触发直连。直连会使用运行后端的这台机器的网络和临时磁盘，包含下载、上传到 R2 和读回校验。任务继续使用原来的租约、重试次数、去重和校验流程。

在项目根目录以运行后端的用户执行。设置立即用于后续补下载，关闭时允许已开始的传输结束。

```bash
.venv/bin/python -m worker.media_fallback     # 查看本机设置
.venv/bin/python -m worker.media_fallback 2   # 允许本机补下载，最多两路，可选 1 到 4
.venv/bin/python -m worker.media_fallback 0   # 关闭本机补下载
```

本机选项保存在 `.state/media-fallback.json`，绑定 Linux 机器标识和主机名。不要将它复制进镜像或迁往其他主机。标识不匹配或文件不可读时保持关闭。搬家时先停旧后端，避免两个后端同时处理同一队列。

### 排查与回退

**完全停用 Worker**　同时移除后端的 `ARCHIVE_MEDIA_WORKER_URL` 和 `ARCHIVE_MEDIA_WORKER_TOKEN`，再重启后端。保留 `ARCHIVE_STORAGE=r2` 时，所有新媒体都会由服务器下载、校验和上传。已落库媒体仍沿用原路径。修复配置后可从管理页重试已暂停任务。

| 状态 | 处理 |
| --- | --- |
| `edge_config` 或 `edge_not_configured` | 检查 R2 模式、HTTPS 根地址、密钥长度和绑定名称 |
| `edge_auth` | 检查两侧密钥是否相同，以及额外访问控制是否拦截请求 |
| `edge_wrong_bucket` 或 `edge_object_mismatch` | 检查两个桶名、实际绑定、S3 访问权限和对象元数据，暂停接入直至探测通过 |
| `edge_mp4_required`、`edge_invalid_media` | 确认来源提供完整的 MP4 或受支持的图像，只有 HLS 时可关闭采集 Worker 后用原下载器重试 |
| `edge_upstream_429`、`edge_unavailable` 或 `edge_unreachable` | 查看上游限流、Worker 资源和连通性。队列按退避时间和尝试上限处理，可先降低并发 |
| `edge_daily_limit` | Cloudflare 返回 1027，采集队列等待 UTC 零点重置，不消耗本次重试次数 |
| `edge_channel` | 长连接中断或回执不完整。队列按退避策略重试，暂存对象由生命周期规则兜底 |
| `edge_resource_limit` | Worker 返回 1102。查看 Cloudflare 的 CPU 和内存指标。单个文件反复超限时，提高并发无法增加该请求的资源额度 |

## 运行边界

- 允许 `pbs.twimg.com`、`abs.twimg.com` 的 JPEG、PNG、GIF、WebP、AVIF 以及 `video.twimg.com` 的 MP4 和 MP4 动图。只接受 HTTPS 直链。拒绝重定向、局部响应、任意转发头和超额数据。受保护内容仍由网站权限控制，Worker 不接收 X Cookie。
- 每次下载边读边计算 SHA-256，以 5 MiB 分片暂存，写入正式对象后再流式读回校验。图像检查文件标识、尺寸和支持的文件尾特征，PNG 按分块长度匹配完整的 IEND 及其 CRC。JPEG、PNG 结束标记后的 ASCII 空格填充原样保留，参与大小限制和哈希校验。视频检查 MP4 容器、轨道、编码、尺寸和时长，索引区上限 8 MiB。这里没有逐帧解码或 HLS 拼接。需要原有本地媒体校验和 HLS 恢复能力时，保留原下载路径。
- 媒体首次下载遇到来源 404 时，队列释放当前任务，约 5～6 分钟后按原地址复查一次。如果来源要求等待更久，就遵守该等待时间。再次返回 404 时暂停，保留原始记录。权限拒绝、410 和格式校验失败不触发这次复查。
- PostgreSQL 继续管理租约、重试、权限和去重。后端按哈希选择既有对象，或预留新的 `objects/前两位/完整哈希/上传代号`。Worker 对新键执行条件写入并读回校验哈希。后端核对对象元数据和任务归属后才发布。头像、头图、正文附件的角色保留在 `media_slots`，同一文件可有多个角色。不要手工改名或移动桶中的对象。
- 数据落库确认和媒体可用是两个阶段。启用后会有额外的 R2 暂存、读回和删除操作。大视频需要核对 [Workers 运行限制](https://developers.cloudflare.com/workers/platform/limits/) 与自己的套餐，配置的文件上限不代表每次都能在 CPU 和请求时限内完成。
- `GET /v1/channel` 用相同的 Bearer 令牌升级到 WebSocket。每条连接最多处理 12 条按序编号的 JSON 命令，每条最大 16 KiB，同时只处理一条。命令使用 `id`、`action`、`body` 字段，响应包含 `id`、`status`、`body`。图片的 `stage`、`publish`、`discard` 与 HTTP 共用校验流程。
- v1.0 由本站调度。`GET /v1/health` 与 `POST /v1/probe`、`/v1/stage`、`/v1/publish`、`/v1/discard` 均需 `Authorization: Bearer <API_TOKEN>`。POST 仅接受 JSON，包含 `bucket`，最大 16 KiB。`stage` 另需 `url,kind,limit`，`publish` 另需 `stage,key,bytes,mime,sha256`，`discard` 只接收额外的 `stage`。发布响应丢失后，同一键可重复核验。错误只返回分类、是否可重试和可选等待时间。

- [云端打包](../../docs/cloud-exports.md) 通过 `POST /v1/pack` 或同一鉴权通道的 `pack` 指令执行。输入只能指向本站约定的哈希路径和私有离线包分片。Python 先在数据库预留额度，再签发上传并指挥组装。后端令牌仅留在受信任的服务中。禁止把这个接口或令牌提供给浏览器。

## 更新已有 Worker

在已登录 Wrangler 且有目标账户权限的环境中，确认 `wrangler.local.jsonc` 已指向对应的 Worker 和当前桶。从站点仓库根目录执行以下命令，更新采集代码后验证读写权限。Worker 仍使用已经配置的密钥。

```sh
cd cloudflare/ingest
npm ci
npm test
npm run deploy
cd ../..
./scripts/run --check-media-worker
```

## 从源码构建（可选）

在仓库的 `cloudflare/ingest` 或解压后的源码目录使用 Node.js 24。以下步骤只做本地测试与打包。

```sh
npm ci
npm test
npm run dry
python3 package_worker.py
```

生成的单文件和 ZIP 位于 `.build/`。脚本按文件清单打包，不包含本地环境配置或账户凭据。请把自己的桶名写入 `wrangler.local.jsonc`，保留原始模板。

如需使用 Wrangler 发布，先复制 `wrangler.jsonc` 为 `wrangler.local.jsonc`，将两处 `replace-with-private-bucket` 改成同一个桶名，确认账号与独立的 Worker 名称，再执行下列命令。密钥只在提示中输入。配置未完整时接口拒绝服务。

```sh
npx wrangler deploy --dry-run --config wrangler.local.jsonc
npx wrangler deploy --config wrangler.local.jsonc
npx wrangler secret put API_TOKEN --config wrangler.local.jsonc
```

在仓库根目录运行 `./scripts/test` 可验证后端，已安装上述 Node 依赖时还会在隔离环境中用 H.264 测试片联调 Python、workerd 和本地模拟桶。不要向测试环境提供真实凭据。
