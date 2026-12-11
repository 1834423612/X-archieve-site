# X 私人归档

把仍可访问的帖子、作者资料、图片和视频保存在自己的 PostgreSQL 和对象存储中。阅读页面只访问归档服务。页面基于 TweetNook 的开源归档界面适配，使用 Next.js、Tailwind CSS 和本地打包的 Iconify 图标。[TweetNook](https://github.com/GezerWezer/TweetNook)

## 在 WSL Ubuntu 启动

需要 Node.js 22.13+ 或 24、npm、Python 3.11+、venv，以及 PostgreSQL 客户端命令。在 Linux x64 上，启动脚本可以在项目内安装独立 PostgreSQL。已有 PostgreSQL 16+ 时，将 `DATABASE_URL` 指向本项目专用的空数据库即可。

```bash
cd ~/projects/X-archieve-site
cp -n .env.example .env
./scripts/run
```

默认在 [localhost:3000](http://localhost:3000) 阅读。API 监听本机 8810 端口。用 Ctrl-C 停止本次启动的应用进程，独立数据库可以用 `scripts/local-db stop` 停止。端口可在 `.env` 中设置。初始档案为空，示例文件仅在手动导入时显示。

## 保存内容

| 手头的内容 | 操作 | 得到的结果 |
| --- | --- | --- |
| 一个公开帖子链接 | 管理归档 → 帖子链接 | 后台读取正文、引用和可取得的附件，媒体单独下载、校验 |
| 一个公开作者 | 管理归档 → 账号来源 | 先解析稳定用户 ID，再使用游标分页，定期检查新帖 |
| X 导出的喜欢或书签 | 导入对应的 `like.js`、`bookmark.js` 或 JSON | 直接保存文件中的 ID 和正文。可以选择为可访问的帖子补全资料 |
| 已有 gallery-dl 目录 | `.venv/bin/python -m worker.cli import-gallery /path/to/archive` | 按本包配置读取 `.post.json`、`.media.json` 和同名媒体文件 |
| muse-xkit 已保存的时间线 | 在「导入文件」选择其时间线 JSON，或运行下方的 `import-json` | 可直接读带末尾状态行的原始导出。保留 FxEmbed 帖子的来源和附件，RSS 摘要标为不完整。 |
| 本项目交换格式 | 网页导入 JSON，或 `.venv/bin/python -m worker.cli import-json examples/first-import.json` | 归档正文、回复、引用和媒体任务；平台 ID 必须是字符串 |

时间线默认从 FxEmbed 的公开接口读取。它接收提交的帖子 ID 或账号，下载图片和视频时，相应 CDN 会看到下载服务器的 IP。日常浏览已验证的附件不向 X、FxEmbed 或图标服务发送请求。上游拒绝访问、帖子消失或限流时，任务会记录原因并暂停，既有档案继续可读。[公开时间线接口](https://docs.fxembed.com/api/twitter/operations/2profilehandlestatuses/) · [公开单帖接口](https://docs.fxembed.com/api/twitter/operations/2statusid/)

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

## 在作者页下载离线阅读包

打开归档作者主页，点击**生成离线包**。后台任务会打包这位作者时间线里实际归档的事件、正文和可校验的媒体。页面会显示排队和生成状态，离开再回来也能继续查看。同一账号的重复点击会合并到正在处理的任务。就绪后点击**下载 ZIP**，完整解压到一个目录，再双击 `index.html` 即可离线阅读。

服务端文件默认保留 24 小时，期限从生成完成时起算。通过 `ARCHIVE_EXPORT_TTL_SECONDS` 调整秒数，通过 `ARCHIVE_EXPORT_DIR` 指定 API 和工作进程都能访问的私有目录，默认是 `.state/exports`。后台会清理过期、已撤销或生成失败的临时文件。若包中包含的帖子被本地删除，服务会立即拒绝该包的新下载；已下载的副本由持有人管理。失败、过期或撤销后可在作者页重新生成。命令行 `export-reader` 仍可独立将阅读包写到指定位置。

