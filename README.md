# 备份站 · 私人归档

把仍可访问的帖子、作者资料、图片和视频保存在自己的 PostgreSQL 和对象存储中。阅读页面只访问归档服务。备份站独立运行，使用 Next.js、Tailwind CSS 和本地打包的 Iconify 图标。部分归档组件源自 [TweetNook](https://github.com/GezerWezer/TweetNook)，详见[署名说明](web/TWEETNOOK-NOTICE.md)。

## 在 WSL Ubuntu 启动

需要 Node.js 22.13+ 或 24、npm、Python 3.11+、venv，以及 PostgreSQL 客户端命令。在 Linux x64 上，启动脚本可以在项目内安装独立 PostgreSQL。已有 PostgreSQL 16+ 时，将 `DATABASE_URL` 指向本项目专用的空数据库即可。

```bash
cd ~/projects/X-archieve-site
cp -n .env.example .env
./scripts/run
```

开发时只打开 [localhost:3000](http://localhost:3000)。`./scripts/run` 同时启动 Next.js 开发服务器及一个包含 API 和抓取队列的 Python 后端。两者通过私有 Unix 套接字 `.runtime/archive-api.sock` 通信。3000 已占用时会提示并退出，不自动改端口。按 Ctrl+C 停止本次应用，等正在处理的任务写完后退出。

也可以分两个终端启动。在项目根目录运行 `./scripts/run --backend-only`，在 `web` 目录运行 `npm run dev`。前端保存后自动刷新。后端监视 `worker/*.py` 和 `db/*.sql`，修改后会先停止接新任务，等在途任务落库再重载。新增迁移请使用新文件名。调整 `.env` 后重新启动。使用独立的本机 PostgreSQL 时，可另用 `scripts/local-db stop` 停止该数据库。

远程数据库只需设置一条 `DATABASE_URL`。把下方示例换成实际的账号、密码、证书域名、端口和库名。密码里的保留字符需按 URL 编码。部署到另一台机器时也可直接通过环境变量提供同一链接。请使用带系统根证书的环境，保留证书和主机名校验。无需 SSH 密钥。对象存储仍单独使用 R2 环境变量。开发服务器仅监听本机，勿直接暴露给公网。

```dotenv
DATABASE_URL='postgresql://user:password@db.example.com:5432/archive?sslmode=verify-full&sslrootcert=system&connect_timeout=10'
```

### 手机通过 Tailscale 访问

如果电脑已有仅限 tailnet 的 TCP 3000 转发到 `127.0.0.1:3000`，在根目录 `.env` 设置 `ARCHIVE_TAILSCALE_HOSTS`，值为这台电脑的 Tailscale IP 和完整的 MagicDNS 名称，用英文逗号隔开。不要填写协议、端口、通配符或手机的 IP。IPv6 地址需要方括号。重启 `./scripts/run` 后，手机连入同一 tailnet，用 `http://电脑的Tailscale地址:3000` 打开。网页、API 和媒体入口共用同一个端口。

默认不启用额外地址。此配置只校验主机名与请求来源，访问权限仍由 Tailscale 网络规则控制。可访问该端口的设备也能使用归档管理功能。不要把开发服务器转发到公网。

## 浏览和更新快照

- 首页「为你推荐」默认按发帖时间展示本站原帖。「正在关注」只显示本站同步列表中的账号。点顶栏的加号可按日期、内容类型、作者、发帖时间或归档时间筛选。账号的「关注」会开启定期同步，暂停时保留已存的内容。
- 点击正文查看帖子、引用、父帖和已归档的多级回复。单次最多显示 500 条回复，打开子帖可继续查看。互动数字取自已保存的来源记录。本地喜欢和书签单独记录。
- 点帖子右上角的省略号，再选「更新归档快照」重新请求此帖及公开回复。内容变更时可在详情底部「历史版本」查看不同版本的正文、文章及本地附件。相同内容会复用已有版本。抓取失败不会清空旧版本，尚未下载校验的媒体无法离线播放。
- 手机可横滑切换首页时间线，点左上角头像打开导航。桌面按 `N` 快捷备份，`/` 搜索，`?` 打开设置。灯箱支持左右方向键、轻扫和缩放，按 Esc 退出。
- 多图和多视频沿正文横向排列。桌面大图右侧可查看帖子和已存回复，双箭头可折叠侧栏，点击画面外空白或按 Esc 关闭。
- 视口内默认只静音循环播放一条视频。预览时左下角显示剩余时间，播完自动从头开始。移动鼠标、轻触画面或用键盘聚焦会显示底栏并收起倒计时。手机再次轻触画面收起控件，点底栏按钮暂停。桌面也可单击画面暂停。手动暂停后保留底栏。关闭自动播放或系统要求减少动态效果时，可手动播放，不自动循环。单视频在帖内与大屏之间切换时保留进度、倍速和音量。
- [抓取管理](http://localhost:3000/crawl) 支持按行批量提交最多 50 条帖子链接或账号，查看队列和错误原因，暂停、恢复、重试任务或立即同步账号。[管理归档](http://localhost:3000/manage) 保留本地导入、历史搜索和重复内容整理。

## 保存内容

只有明确添加的账号会定期同步。归档作者目录包含主动添加的账号、手动归档的单帖作者及明确导入的主帖作者。评论、引用和转帖中的其他作者不会因此进入目录或加入同步。后台会跳过推荐卡片和无法关联到请求帖的会话分支。主页的动态数包含转帖，可能多于去重后的帖子数。

抓取管理会先保存核验过的账号资料，优先下载头像和横幅。新采集的评论只保留展示和关联所需的作者信息，不为评论者单独排队下载头像和横幅。图片请求原图，视频按来源标明的分辨率、码率排序，HLS 主列表也按这个顺序选流。来源没有提供的原文件无法据此还原。

在「抓取管理」粘贴公开主页、账号的媒体/回复/转帖页或单帖链接即可入队。支持 x.com、twitter.com 及其 www 和 mobile 子域，识别图片和视频分享链接。后台只解析账号名或十进制帖子 ID，丢弃分享参数，不从浏览器取登录信息，也不会请求用户输入的任意地址。私信、列表和搜索链接不属于账号或单帖归档。

账号会先按 [FxEmbed 账号资料](https://docs.fxembed.com/api/twitter/operations/2profilehandle/) 查找数字 ID。配置 `FXEMBED_PROFILE_ORIGIN` 后，仅在资料查询遇到 404、5xx 或连接失败时才会向指定的自建实例提交用户名。两边都不可用时，可以用该作者的一条公开帖子验证身份。限流和明确的重试时间优先，不用切换来源绕过冷却。

账号优先抓取含本人回复的时间线。每个接口独立使用自己的游标，父帖只作上下文，转帖按转帖人归属。时间线不可用时可退到普通帖子和[媒体列表](https://docs.fxembed.com/api/twitter/operations/2profilehandlemedia/)。仅抓到媒体的任务显示“部分完成”，下次同步会重试时间线。主页计数是抓取当时的参考值，无法证明已取回未公开或已删除的内容。单帖任务另按[会话接口](https://docs.fxembed.com/api/twitter/operations/2conversationid/)收集可见回复，账号同步不会对所有帖子递归抓取第三方评论。

当带回复接口首次退回普通帖子或媒体列表时，后台会在 5 分钟内再同步一次。若仍无法读取，恢复正常同步间隔。上游的冷却时间始终优先，需要保持后台运行。

账号分页时，如果不同游标重复返回相同帖子或游标失效，后台会保留断点，延迟重试并安排尚可使用的普通帖子或媒体列表独立补抓。连续的上游服务错误也会触发退避和补抓。重复失败的历史页会单独留待重试，账号仍会检查新帖。遇到限流或明确的等待时间会先冷却。升级后，旧版因游标重复、页数上限或通用来源错误暂停的最近一条账号主任务会自动重试一次。手动暂停的目标保持暂停。

需要按本人权限查看受保护帖子时，可使用[本机只读 OAuth 工具](docs/private-x.md)。默认关闭，不接入公共 Worker、网站或同步队列。X 官方 API 读取可能收费。

设置 `ARCHIVE_MEDIA_WORKERS=2` 可以让两条下载任务并行处理，独立于单个时间线调度器。设为 0 恢复串行。载入环境变量后，运行 `.venv/bin/python -m worker.audit_account 用户名1 用户名2` 可只读检查账号计数、下载延迟、校验结果和待处理任务。

| 手头的内容 | 操作 | 得到的结果 |
| --- | --- | --- |
| 一个公开帖子链接 | 首页备份或抓取管理 | 后台读取正文、引用、可见回复和可取得的附件，媒体单独下载、校验 |
| 一个公开作者 | 管理归档 → 账号来源 | 先解析稳定用户 ID，再使用游标分页，定期检查新帖 |
| X 导出的喜欢或书签 | 导入对应的 `like.js`、`bookmark.js` 或 JSON | 直接保存文件中的 ID 和正文。可以选择为可访问的帖子补全资料 |
| 已有 gallery-dl 目录 | `.venv/bin/python -m worker.cli import-gallery /path/to/archive` | 按本包配置读取 `.post.json`、`.media.json` 和同名媒体文件 |
| muse-xkit 已保存的时间线 | 在「导入文件」选择其时间线 JSON，或运行下方的 `import-json` | 可直接读带末尾状态行的原始导出。保留 FxEmbed 帖子的来源和附件，RSS 摘要标为不完整。 |
| 本项目交换格式 | 网页导入 JSON，或 `.venv/bin/python -m worker.cli import-json examples/first-import.json` | 归档正文、回复、引用和媒体任务；平台 ID 必须是字符串 |

时间线默认从 FxEmbed 的公开接口读取。它接收提交的帖子 ID 或账号，下载图片和视频时，相应 CDN 会看到下载服务器的 IP。日常浏览已验证的附件不向 X、FxEmbed 或图标服务发送请求。上游拒绝访问、帖子消失或限流时，任务会记录原因并暂停，既有档案继续可读。[公开时间线接口](https://docs.fxembed.com/api/twitter/operations/2profilehandlestatuses/) · [公开单帖接口](https://docs.fxembed.com/api/twitter/operations/2statusid/)

单帖任务优先使用 FxEmbed 的 `/2/conversation/{id}`。会话第一页返回 404、服务错误或内容不可用时，可依次尝试 `/2/status/{id}` 和 `/status/{id}`。这些都是 FxEmbed 公开端点。后两者只能保存单帖。账号同步不逐条展开评论。要补抓某条帖子的回复，请另外提交该帖链接。程序不读浏览器登录信息。

同一工作进程对同一个公开 API 主机的请求默认间隔 6 秒，可通过 `ARCHIVE_PAGE_INTERVAL` 修改。收到限流时记录来源冷却期，遵守 Retry-After。会话默认按热度翻页，去重后若直接回复数仍低于来源声明，在页数预算内尝试按时间补抓。管理页分别显示所有已存评论、其中的直接回复及来源声明数。来源翻完或数字相等均无法证明全部评论可见。

需要备用付费来源时，配置 `TWITTERAPI_IO_KEY` 和 `ARCHIVE_ENABLE_PAID_FALLBACK=1` 后重启。公开数据源持续返回服务端错误时，后台才切换至 TwitterAPI.io，并从该提供商自己的游标起点读取。手动运行以下命令会使用已配置的付费搜索接口查询半开日期区间。每轮达到 `ARCHIVE_PAGES_PER_RUN`（默认 25 页）会保留历史游标，等待手动继续。端点翻完只代表该次查询结束。[TwitterAPI.io 分页](https://docs.twitterapi.io/pagination)

```bash
# 独立运行 CLI 时，先为当前 shell 加载本项目配置。
set -a; source .env; set +a
.venv/bin/python -m worker.cli backfill ACCOUNT 2025-01-01 2025-02-01
.venv/bin/python -m worker.cli import-collection /path/to/like.js
```

站内喜欢、书签和分享链接用于本地档案。单帖永久删除会写入排除日志并解除所有版本的文件引用。其他帖子或头像仍在使用的文件继续保留。完全相同的图片可按作者设置后续跳过规则，已经归档的图片保持可读。

## 历史搜索与采集进度

在管理页选择“历史时间段”，输入用户名与 UTC 起止日期。结束日期当天不计入查询。例如要保存 1 月 1 日到 1 月 31 日，结束日期填 2 月 1 日。只有服务端配置了 `TWITTERAPI_IO_KEY`，并且提交前勾选付费确认，管理页才会将查询加入队列。重复提交同一账号及区间会返回已有任务。

“采集进度”显示来源、目标、任务类型、请求区间、成功读取页数以及实际观察到的主帖时间。区间内主帖引用的旧帖可作为上下文保留。待解析、达到页数上限、游标重复和读至来源末尾分别显示。空页也可推进有效游标。旧备份缺失的时间保持未知。

## 存储与恢复

业务表使用 PostgreSQL 的 `xarchive` schema，与数据库名独立。迁移记录保存在 `public.xarchive_migrations`。新库应使用独立的 `ARCHIVE_JOURNAL_DIR` 和 `ARCHIVE_EXPORT_DIR`，防止与旧库混用。跨公网连接 PostgreSQL 时请使用校验证书的 TLS 或经核实的 SSH 隧道。

### 私有媒体域名

使用自定义域名时，将 [媒体 Worker](cloudflare/media.mjs) 的 `ARCHIVE` 绑定到私有 R2 桶，`ORIGIN` 配置为 HTTPS 域名，`SIGNING_SECRET` 作为 Worker 密钥保存。将相同的域名和密钥分别写入后端环境的 `R2_SIGNED_ORIGIN` 和 `R2_SIGNING_SECRET`。使用独立的高强度随机密钥，不要复用 R2 写入凭据。仅给 Worker 绑定域名，不公开桶或 r2.dev 端点。原生 S3 预签名链接仅适用于 [R2 S3 API 域名](https://developers.cloudflare.com/r2/api/s3/presigned-urls/)。

通过 `./scripts/run` 启动可同时载入服务端配置。单独构建前端时只需提供 `ARCHIVE_API_ORIGIN` 与 `R2_SIGNED_ORIGIN`。读取已验证的附件时，站内接口会签发 15 分钟有效的链接，持有链接的人可在有效期内读取单个文件。域名支持 GET、HEAD 和单区间 Range，不支持上传和列目录。下载按钮通过站内代理提供文件。去掉签名配置并重启后可恢复全量代理。

### 写入与校验

本机试用默认把媒体写入 `.state/media`。正式使用 R2 时，将 `ARCHIVE_STORAGE` 设为 `r2`，填写 `.env.example` 列出的账户、私有桶和访问密钥。后端通过 S3 API 写入独立对象键、读回核对 SHA-256，再发布站内媒体地址。视频支持单区间 Range。已有本地副本仍需保留原目录。R2 接口与本地磁盘的设置见同一份环境文件。[Cloudflare R2 S3 API](https://developers.cloudflare.com/r2/api/s3/api/)

```bash
.venv/bin/python -m worker.cli backup /path/to/new-backup.zip --database-dump
.venv/bin/python -m worker.cli verify-backup /path/to/new-backup.zip
# 在新环境中配置独立数据库和对象存储，启动网页和后台之前执行
.venv/bin/python -m worker.cli restore /path/to/new-backup.zip --journal /path/to/latest-exclusions
```

加上 `--database-dump` 后，同一个 PostgreSQL 快照还会生成原生 `database.dump`，保留项目 schema 的表、队列和索引；清单记录迁移版本。该选项需要与服务器兼容的 `pg_dump`。可以在另一台机器运行 `verify-backup`，逐文件核对散列及媒体引用，无需连接数据库。将备份目的地选到独立磁盘可保留第二份媒体字节。

恢复可运行的网站时，先准备空数据库和空媒体目录，用上面的 `worker.cli restore` 读取整个 ZIP 并指定最新删除日志，然后启动服务。它会建立迁移记录、重建已验证的媒体副本，并逐条过滤已删除的正文。包内的 `database.dump` 供在隔离数据库中用 `pg_restore` 做取证、核对队列或查询当时的原始表。这个单独文件保存的是快照时的删除状态，包内清单列出迁移文件名，媒体字节位于 `objects/`。

备份包含 JSONL、SHA-256 清单、已验证媒体、账号资料、书签、跟踪目标与分页断点。定期将 `ARCHIVE_JOURNAL_DIR`（默认 `.state/exclusions`）独立复制到备份盘；即使从较旧的备份包恢复，也要提供**最新**排除目录。保管 `.state/transfers` 与正在运行的数据库，供中断传输的回收使用。数据库、媒体、私钥和备份包均位于 Git 忽略范围或用户指定的独立目录中。

本机服务仅监听回环地址。如通过自己的 HTTPS 反向代理使用，配置 `ARCHIVE_PUBLIC_ORIGIN` 和 `ARCHIVE_PASSWORD`，让代理传递正确的主机、协议及 Authorization 请求头。归档 API 和媒体请求会验证密码。

## 验证

```bash
./scripts/test
cd web
npm ci
npx playwright install chromium
npm test
```

后端验证使用一次性 PostgreSQL 数据库；浏览器测试覆盖桌面和手机操作。归档只保存实际读到的数据。已封禁账号此前没有存档的帖子、受保护内容和端点未返回的历史，都不会被计作已保存。

## 管理离线阅读包

在主导航或手机侧栏打开「离线包」(`/exports`)，点击「新建离线包」按名字或 @用户名搜索归档作者。这里可以查看进行中的任务、分页浏览历史、下载有效的 ZIP 和重新生成。列表会在后台刷新，下载前再次核对文件状态和下载接口。

打开归档作者主页，点击**生成离线包**。离线包有独立队列，无需等采集和媒体下载队列清空。同一账号的重复点击会合并到正在处理的任务。生成时只打包已归档的时间线事件、正文和可校验的媒体。如果页面提示缺少附件，待下载完成后可重新生成。

排队和生成期间可以离开作者页，稍后回来查看进度。就绪后点击**下载 ZIP**，完整解压到一个目录，再双击 `index.html` 即可离线阅读。

服务端文件默认保留 24 小时，期限从生成完成时起算。通过 `ARCHIVE_EXPORT_TTL_SECONDS` 调整秒数，通过 `ARCHIVE_EXPORT_DIR` 指定 API 和工作进程都能访问的私有目录，默认是 `.state/exports`。相对路径以项目根目录为准。后台会清理过期、已撤销或生成失败的临时文件。若包中包含的帖子被本地删除，服务会立即拒绝该包的新下载。已下载的副本由持有人管理。命令行 `export-reader` 仍可独立将阅读包写到指定位置。

