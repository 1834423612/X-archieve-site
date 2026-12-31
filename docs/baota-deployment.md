# 在宝塔部署私人归档站

准备一台装有宝塔 Linux 面板、Nginx 的服务器，一个已解析到服务器的域名，以及一个 PostgreSQL 16+ 专用数据库。下文把 `archive.example.org` 换成自己的域名。

**只保活两个项目**。Node 运行网页，Python 运行 API、抓取和离线包队列。两者通过本机套接字通信。对外只开放 HTTPS 和必要的 HTTP 跳转、证书验证，不放行项目端口。迁移已有站点时，先看文末的迁移说明。

## 1. 上传源码并填写配置

1. 宝塔「文件」中上传并解压到 `/www/wwwroot/xarchive`。直接打开这个目录应能看到 `scripts/run`、`requirements.txt` 和 `web/package.json`。打开「显示隐藏文件」。**不要把这个目录设为静态或 PHP 网站根目录**，里面存有密钥。
2. 在「网站 → Node项目 → Node版本管理器」安装 **Node 24**，把「命令行版本」也设为 24。已有其他项目依赖不同版本时，给本项目单独设置 PATH。参考[宝塔 Node 项目说明](https://docs.bt.cn/user-guide/site/nodejs)。
3. 在项目根目录复制 `.env.example` 为 `.env`，编辑对应行，去掉行首 `#`。已有配置时直接修改原件。远程数据库连接示例见下方，用户名、密码、主机名和库名都要替换，密码中的保留字符需按 URL 编码。

```dotenv
DATABASE_URL='postgresql://USER:PASSWORD@db.example.org:5432/DBNAME?sslmode=verify-full&sslrootcert=system&connect_timeout=10'
ARCHIVE_PUBLIC_ORIGIN=https://archive.example.org
ARCHIVE_STORAGE=local
```

使用小写 HTTPS 域名，不带尾斜杠、路径或端口。生产模式自动启用站内登录，无需 `ARCHIVE_PASSWORD`、额外的 Nginx 密码或 Tailscale 配置。数据库账号需要能创建 `xarchive`、`site_reader` 两个 schema 和 `public.xarchive_migrations` 表。已有 R2 媒体时，将 `ARCHIVE_STORAGE` 改为 `r2`，从原配置复制 `R2_ACCOUNT_ID`、`R2_BUCKET`、`R2_ACCESS_KEY_ID`、`R2_SECRET_ACCESS_KEY`。保持桶为私有。默认 `R2_READ_MODE=direct`，登录授权后浏览器直读 R2，无需部署预览 Worker。需要自定义域名或每次读取重新鉴权时，见[私有媒体域名](../README.md#私有媒体域名)。

## 2. 一次性安装和构建

两个项目使用**同一个独立非 root 用户**，下文用 `xarchive`。首次安装可在宝塔「终端」以管理员身份运行下列命令。示例用 Ubuntu 24.04，需有 Python 3.11+、`python3-venv` 和 `util-linux`。已创建用户可跳过第一行。

```bash
useradd --system --user-group --home-dir /www/wwwroot/xarchive --shell /usr/sbin/nologin xarchive
cd /www/wwwroot/xarchive
chown -R xarchive:xarchive /www/wwwroot/xarchive
chmod 700 /www/wwwroot/xarchive scripts/run
chmod 600 .env
runuser -u xarchive -- env PATH="$PATH" bash -e <<'SETUP'
node -v
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
npm --prefix web ci
./scripts/run --build
SETUP
```

确认显示 `v24.x` 并且构建成功。若提示找不到 Node，在宝塔终端用 `command -v node` 找到安装位置，把包含 `node` 的目录加入两个项目的 PATH，后台生成离线包也会用它。

**调整预览时效**　在「文件」里打开项目根目录的 `.env`。R2 直读默认 1 小时。需要一天时，加入 `R2_PREVIEW_TTL_SECONDS=86400`，保存后重启 Python 项目即可。每次访问站内媒体地址仍会检查权限，已复制的直链在过期前仍可能可用。

**云端离线包**　使用 R2 时先更新 [采集 Worker](../cloudflare/ingest/README.md#更新已有-worker)，再部署网站。将 `ARCHIVE_EXPORT_MODE=worker` 写入后端环境，确认与媒体采集使用同一个私有桶。Python 负责权限、排队和阅读器文件，Worker 在 R2 组装媒体。超限或配置异常时停止。升级后在项目根目录执行 `scripts/run --export-usage` 查看站点打包额度。首次部署的合成验证与限额说明见[云端打包](cloud-exports.md)。

**自动过期**　在该桶的「设置 → 对象生命周期规则」分别给 `offline-packages/` 和 `__xmedia_tmp/` 两个前缀设置 1 天后删除对象并中止未完成的分片上传。保留末尾斜杠和原有其他规则，禁止将删除规则应用到整个桶。网站会自动清理过期记录，详见[管理离线阅读包](../README.md#管理离线阅读包)。

**从旧版升级**　在下面的更新流程中，先用项目虚拟环境执行 `.venv/bin/python -m pip install -r requirements.txt`，再执行 `./scripts/run --build` 并重启 Python 和 Node 项目。切换读取方式后，已打开的网页请刷新一次，以载入新的媒体域名策略。

**媒体下载方式**　希望节省服务器流量时，在「文件」编辑 `.env`，按[采集 Worker 指南](../cloudflare/ingest/README.md)填好 R2、Worker 地址和令牌。`ARCHIVE_MEDIA_WORKERS` 建议先填 `4`，有余量再调高，最高 `40`。修改后重启 Python 项目。地址和令牌都留空会让服务器直接下载所有媒体。

Worker 模式下直连补下载默认关闭。要查看当前服务器设置，在宝塔终端执行下面两行。只有明确接受本机额外流量时，才在第二行末尾加 ` 2` 开启两路补下载。加 ` 0` 关闭，无需重启。迁移时跳过 `.state/media-fallback.json`，在新设备上单独选择。

```bash
cd /www/wwwroot/xarchive
runuser -u xarchive -- .venv/bin/python -m worker.media_fallback
```

## 3. 在面板保活前后端

| 面板选项 | 后台 | 网页 |
| --- | --- | --- |
| 入口 | 网站 → Python项目 → 添加项目 | 网站 → Node项目 → 添加 Node 项目 |
| 项目名称 | xarchive-api | xarchive-web |
| 项目目录 | `/www/wwwroot/xarchive` | `/www/wwwroot/xarchive/web` |
| 启动方式 | 命令行启动 | 默认项目 → 自定义启动命令 |
| 启动命令 | `/bin/bash /www/wwwroot/xarchive/scripts/run --production-backend` | `/bin/bash /www/wwwroot/xarchive/scripts/run --production-web` |
| 端口 | 留空，不绑定域名 | 初始填 3000，不放行端口、不绑定域名 |

先在「Python项目 → Python环境管理 → 添加」纳管第 2 步生成的 `/www/wwwroot/xarchive/.venv`，再给后台选择它。网页选择 Node 24。两个项目的运行用户都选 `xarchive`，开启开机自启，各运行 **1 个进程**。先启动后台，再启动网页。不要选 Gunicorn、uWSGI、`npm run dev` 或另建队列。参见[宝塔 Python 项目说明](https://docs.bt.cn/user-guide/site/python)。

**面板不接受自定义命令、要求后台填 TCP 端口或不支持指定用户时**，在「软件商店」安装[进程守护管理器（Supervisor）](https://www.bt.cn/bbs/thread-34611-1-1.html)。只替换不兼容的项目，先停止并关闭原项目自启，再用表中的目录、用户、命令添加守护，进程数为 1，开启自动启动和异常重启。不要同时用多个工具托管同一服务。

在「文件」打开 `/www/wwwroot/xarchive/.runtime/web.port`，与网页启动日志中的监听端口核对。3000 被其他程序占用时，脚本依次尝试后续端口，生产重启优先使用上次的生产端口。如果面板在启动前就提示端口冲突，在 `.env` 和 Node 项目中将首选端口都改成同一个空闲值，例如 `ARCHIVE_WEB_PORT=3100`。**反代目标始终以实际端口为准**。

## 4. 配置域名与 HTTPS

打开「网站 → 反向代理 → 添加反代 → 添加反向代理项目」，填入域名，目标选择「URL地址」，填写 `http://127.0.0.1:3000`（替换为实际端口），发送域名(host) 填 `$http_host`。在反代列表点「SSL证书」，申请证书并开启强制 HTTPS。关闭代理缓存和内容替换。参考[宝塔反向代理说明](https://docs.bt.cn/user-guide/site/reverse-proxy/)。

在该站点 Nginx 配置的 `server` 内加入下列规则。已有同名指令请修改原值。保留宝塔生成的证书和 HTTPS 跳转。

```nginx
client_max_body_size 20m;
```

在已有的 `location /` 代理块中核对以下配置，避免重复创建代理块。保持 Cookie 和 Set-Cookie 正常透传。检查配置通过后重载 Nginx。参见 [Nginx 代理说明](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)。

```nginx
proxy_set_header Host $http_host;
proxy_set_header X-Forwarded-Host $http_host;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header Origin $http_origin;
proxy_set_header X-Archive-User $http_x_archive_user;
proxy_set_header Range $http_range;
proxy_set_header If-Range $http_if_range;
proxy_cache off;
proxy_buffering off;
proxy_read_timeout 180s;
```

**从旧版升级**　先完成后台和网页升级并启用站内登录。若之前单独为 `/api/private-fx` 和 `/api/private-fx/` 设置了两条 `return 404` 规则，需移除它们才能使用个人归档。让该路径经同一 `location /` 转发给网页，保持浏览器的 Origin 和 X-Archive-User 原值，不要替请求填写管理员身份或伪造同源头。不要把 API 套接字、项目目录或上游会话文件映射成对外路径。

## 5. 创建管理员，给用户授权

1. 浏览器打开 `https://archive.example.org/api/health`，正常显示 `{"status":"ok"}`。这个公开检查只验证 API 和数据库，不能证明抓取或媒体服务正常。
2. 首次启动后，在宝塔「文件」仅由服务器管理员查看 `/www/wwwroot/xarchive/.state/admin-setup.txt`。打开站点首页，选择「创建管理员」，填写用户名、密码及一次性初始化码。不要把该文件放到公开目录或分享给其他人。迁移已初始化的数据库时用原管理员登录。
3. 普通用户在「登录备份站 → 注册账号」创建账号。管理员从「更多 → 用户管理」点进该用户，分别授权抓取账号、抓取帖子、删除帖子、删除媒体、查看受保护归档。用户可从「我的抓取」提交任务。普通用户删除只影响自己的归档。
4. 只想备份自己的 X 账号时，可在「X 绑定与导入」选择导出包，或填主页申请绑定。管理员可在用户详情批准单个申请。详见[账号与数据范围](../README.md#账号与数据范围)。
5. 用隐私窗口检查未登录时只能看见登录页，再用普通账号核对授权范围。管理员在「用户管理」还可以调整其他账号的用户类型。升为管理员会获得全站权限，包括控制个人查询。切勿在共用的浏览器配置文件中保留管理员登录，切换已登录账号无需再次输入密码。

### 可选的个人 Fx 归档

使用「包含转推」时，需同时升级两个项目。在宝塔终端进入 FxEmbed 目录，运行 `npm run build:private`，然后启动新版归档后台。详见[只给一个账号开启转推](fxembed-access.md#只给一个账号开启转推)。

默认关闭。需要时由后端运行用户按[本机 FxEmbed 配置](fxembed-access.md#构建并启用)安装并启用。以上述目录为例，后端在 `/www/wwwroot/xarchive` 时，私有工具目录应为 `/www/wwwroot/FxEmbed`。它不需要公开域名或单独的监听端口。后端进程也要能执行 Node.js。不要将这两个项目目录作为静态站点根目录。

生产模式使用上面的两个启动命令，脚本会为前后端设置 `ARCHIVE_PRODUCTION=1` 和 `ARCHIVE_REQUIRE_LOGIN=1`。请通过与 `ARCHIVE_PUBLIC_ORIGIN` 完全一致的 HTTPS 域名登录本站管理员账号。在「抓取管理 → 需登录」核对是否显示个人会话状态。查看状态不消耗上游额度，按目标确认后才会执行。普通用户不能发起查询。站内登录不能代替后端保存的 X 会话。

## 故障、迁移和更新

- **502 / 503**　看两个项目的日志。检查反代端口与 `.runtime/web.port` 是否一致、两个进程是否同用户、数据库链接是否可用。首次迁移需要时间。
- **403 或登录后反复跳转**　核对浏览器地址、`ARCHIVE_PUBLIC_ORIGIN`、转发头和 Cookie，关闭代理缓存。只有个人查询失败时，再核对两个服务是否都由生产脚本启动、当前站内用户是否仍为管理员，以及旧版路径拦截规则是否仍在。
- **迁移已有站点**　先停旧后台，等队列收尾。迁移完整 PostgreSQL 数据库、媒体、`.env`、`.state`（含用户导入媒体）和外置持久目录。站内归档备份不含用户和个人导入，不能用于整站搬家。不要复制 `.runtime`、虚拟环境或构建产物。
- **更新**　先停网页再停后台。备份代码和数据，更新源码并保留配置、持久目录，重新安装依赖和构建，再按后台、网页的顺序启动。若需回滚，先核对旧版是否兼容当前数据库。若有不兼容迁移，先在独立空库和独立存储恢复备份并核对，再切回。
