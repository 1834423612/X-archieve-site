# 用宝塔和 systemd 部署私人归档站

适用于安装了宝塔 Linux 面板、Nginx 和 systemd 的单台服务器。Next.js 在服务器本地构建和运行，无需 Vercel。命令以 Ubuntu 24.04 为例。将全文的 `archive.example.org` 换成自己的域名。下文约定代码目录为 `/opt/xarchive`，Linux 服务账号和网页登录名都叫 `xarchive`。

| 入口 | 作用 |
| --- | --- |
| `https://archive.example.org` | 宝塔 Nginx 提供 HTTPS 和整站登录保护 |
| `127.0.0.1:3000` | Next.js 生产前端，网页和 `/api` 共用这个入口 |
| `/opt/xarchive/.runtime/archive-api.sock` | 仅本机使用的 Unix 套接字，启动脚本自动连接前后端 |
| 后台服务 | 同一进程运行 API、采集、媒体和离线包队列 |

这是私人站点。**知道登录密码的人也能抓取、导出和删除归档。** 仅向可信管理员开放，能限制来源 IP 或使用私网时优先加上限制。公网只需提供 HTTPS 和必要的 HTTP 跳转或证书验证。不要开放 3000、数据库端口或给后端单独建公网代理。不要将项目目录设为网站根目录。

已有本机数据时，先看 [迁移已有归档](#迁移已有归档)。旧后台在正式切换前必须停止。不要再用宝塔 Node 项目、PM2、计划任务或开发启动脚本重复拉起同一个服务。

## 1. 准备服务器和代码

先确认能通过 SSH 或受保护的面板终端管理服务器。若面板地址以 `http://` 开头，不要通过它输入密码、粘贴配置或上传备份。请先启用可信的面板 HTTPS，或使用受保护的 SSH 连接。下面标注为服务器命令的步骤都在这台 Linux 服务器的终端完成。

在本地项目根目录把已提交的源码打成包。检查包中没有私人文件，再通过安全的文件传输通道上传到服务器的 `/root/xarchive-source.tar.gz`。这个包只用于部署代码，数据库、媒体和本机配置需要单独处理。

```bash
git rev-parse HEAD
git archive --format=tar.gz -o ../xarchive-source.tar.gz HEAD
tar -tzf ../xarchive-source.tar.gz
```

以下服务器管理命令使用 root。先安装基础工具。选择 [Node.js 官方的 24.x 版本](https://nodejs.org/dist/latest-v24.x/)，按 `uname -m` 返回的架构选 Linux x64 或 arm64 的 `.tar.xz`，核对官方校验值后上传为 `/root/node24.tar.xz`。如已系统安装 Node 24 且下面的 PATH 能找到它，可以跳过解压 Node 的两行。

```bash
apt-get update
apt-get install -y ca-certificates curl python3 python3-venv postgresql-client apache2-utils xz-utils nano
install -d -m 0755 /opt/node24
tar -xJf /root/node24.tar.xz -C /opt/node24 --strip-components=1
export PATH=/opt/node24/bin:/usr/local/bin:/usr/bin:/bin
node --version
npm --version
python3 --version
```

确认 Node 显示 `v24.x`，Python 至少为 3.11。systemd 不会自动加载个人终端的 nvm 配置。后台生成离线包也会调用 Node，所以两个服务都要能找到它。

首次安装时创建独立账号和空目录。若已存在同名账号或目录，先确认归属，避免覆盖原有文件。

```bash
useradd --system --user-group --home-dir /opt/xarchive --shell /usr/sbin/nologin xarchive
install -d -o xarchive -g xarchive -m 0700 /opt/xarchive
cd /opt/xarchive
runuser -u xarchive -- tar -xzf - < /root/xarchive-source.tar.gz
runuser -u xarchive -- chmod +x scripts/run
```

## 2. 配置数据库和存储

需要 PostgreSQL 16 或更新版本。已有可用的专用库时直接复用。若在全新的 Ubuntu 24.04 服务器上从零建库，可运行以下命令，按提示为数据库账号设置单独的密码。数据库账号与 Linux 账号各自管理。

```bash
apt-get install -y postgresql
runuser -u postgres -- createuser --pwprompt --no-superuser --no-createdb --no-createrole xarchive
runuser -u postgres -- createdb --owner=xarchive xarchive
```

首次启动会创建 `xarchive` schema 和 `public.xarchive_migrations` 表。请给专用账号目标数据库的建 schema 权限及 `public` 下建表权限。参考 [PostgreSQL 创建角色](https://www.postgresql.org/docs/current/app-createuser.html)和[创建数据库](https://www.postgresql.org/docs/current/app-createdb.html)。

在项目根目录准备配置，已有配置时先保留原件。

```bash
cd /opt/xarchive
runuser -u xarchive -- touch .env
chmod 600 .env
runuser -u xarchive -- nano .env
```

把下面的配置填入文件，每个键只保留一行。已有文件只修改对应项。替换示例域名和两个密码占位符。用密码管理器生成独立的 32 至 64 位随机字母数字串作为站点密码，最低要求 24 字符。不要把密码写入命令行、systemd 单元、工单或聊天。在 nano 里按 Ctrl+O、回车保存，再按 Ctrl+X 退出。

```dotenv
DATABASE_URL='postgresql://xarchive:REPLACE_DB_PASSWORD@127.0.0.1:5432/xarchive'
ARCHIVE_PUBLIC_ORIGIN=https://archive.example.org
ARCHIVE_PASSWORD='REPLACE_ME'
ARCHIVE_STORAGE=local
```

- `ARCHIVE_PUBLIC_ORIGIN` 必须与浏览器访问地址完全匹配，使用小写 HTTPS 域名，不带尾斜杠、路径或参数。保持 `ARCHIVE_TAILSCALE_HOSTS` 注释状态，不设置 `ARCHIVE_API_SOCKET` 和 `ARCHIVE_API_ORIGIN`。
- 远程数据库使用受信证书域名，例如 `postgresql://USER:PASSWORD@db.example.org:5432/DBNAME?sslmode=verify-full&sslrootcert=system&connect_timeout=10`。密码中的保留字符要按 URL 编码。参见 [PostgreSQL 连接参数](https://www.postgresql.org/docs/current/libpq-connect.html)。
- 使用 R2 时将 `ARCHIVE_STORAGE` 改为 `r2`，补齐 `R2_ACCOUNT_ID`、`R2_BUCKET`、`R2_ACCESS_KEY_ID`、`R2_SECRET_ACCESS_KEY`。已有签名媒体 Worker 时同时设置 `R2_SIGNED_ORIGIN` 和 `R2_SIGNING_SECRET`，保持桶私有。详见 [私有媒体域名](../README.md#私有媒体域名)。
- `scripts/run` 自动读取项目根目录的 `.env`。保持文件所有者为 `xarchive`、权限为 `0600`。不要把它复制到 `web`，也不要把服务器密钥改成 `NEXT_PUBLIC_` 变量。

## 3. 安装依赖并构建

在 `/opt/xarchive` 使用服务账号安装依赖。每行成功后再执行下一行。保留 `web/node_modules`，离线阅读包也需要它。参考 [Python venv](https://docs.python.org/3/library/venv.html)、[npm ci](https://docs.npmjs.com/cli/v11/commands/npm-ci/) 和 [Next.js 自托管](https://nextjs.org/docs/app/guides/self-hosting)。

```bash
cd /opt/xarchive
export PATH=/opt/node24/bin:/usr/local/bin:/usr/bin:/bin
runuser -u xarchive -- python3 -m venv .venv
runuser -u xarchive -- .venv/bin/python -m pip install -r requirements.txt
runuser -u xarchive -- npm --prefix web ci
runuser -u xarchive -- ./scripts/run --build
```

最后一步从根目录载入生产配置并执行 `next build`。第 4 节的前端服务会执行 `next start`。后台按 HTTPS 识别站点来源，通过私有套接字接收请求，生产模式关闭代码热重载。

## 4. 创建两个 systemd 服务

使用 root 分别创建下面两个文件。路径、账号和 PATH 必须与前面一致。两个进程共用同一非 root 账号，私有套接字无需额外放宽权限。后台收到停止信号后会等待在途工作收尾，预留 960 秒。详见 [systemd 服务设置](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)和[进程停止方式](https://www.freedesktop.org/software/systemd/man/latest/systemd.kill.html)。

### 后台服务

保存为 `/etc/systemd/system/xarchive-backend.service`。

```ini
[Unit]
Description=Private archive API and workers
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=xarchive
Group=xarchive
WorkingDirectory=/opt/xarchive
Environment=PATH=/opt/node24/bin:/usr/local/bin:/usr/bin:/bin
UMask=0077
ExecStart=/opt/xarchive/scripts/run --production-backend
KillMode=mixed
TimeoutStopSec=960
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

### 前端服务

保存为 `/etc/systemd/system/xarchive-web.service`。

```ini
[Unit]
Description=Private archive Next.js frontend
Wants=xarchive-backend.service
After=xarchive-backend.service

[Service]
Type=simple
User=xarchive
Group=xarchive
WorkingDirectory=/opt/xarchive
Environment=PATH=/opt/node24/bin:/usr/local/bin:/usr/bin:/bin
Environment=NODE_ENV=production
UMask=0077
ExecStart=/opt/xarchive/scripts/run --production-web
KillMode=mixed
TimeoutStopSec=960
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

若旧机器还在使用同一个数据库，先停止它的后台，确认没有任务仍在写入。然后启用开机启动。

```bash
systemd-analyze verify /etc/systemd/system/xarchive-backend.service /etc/systemd/system/xarchive-web.service
systemctl daemon-reload
systemctl enable --now xarchive-backend.service xarchive-web.service
systemctl status xarchive-backend.service xarchive-web.service --no-pager
ss -lntp 'sport = :3000'
```

两个服务应为 `active (running)`，3000 应只监听 `127.0.0.1`。首次迁移可能需要一些时间。最终以第 6 节通过 HTTPS 检查数据库连通性为准。

## 5. 在宝塔设置整站登录、HTTPS 和反向代理

### 准备网页登录

Nginx 校验用户名与密码，后端只校验 Basic 密码。这里统一使用登录名 `xarchive` 和 `.env` 中的 `ARCHIVE_PASSWORD`。密码不一致时，浏览器可能反复要求登录。下面的命令只在本机交互提示中输入密码，不要使用 `-b` 或把密码写在命令后。

先运行 `ps -C nginx -o user,group,args`，查看 `nginx: worker process` 使用的组名。示例采用 `www`，若实际是 `www-data` 等名称，请替换下面的组名。不要使用 master 进程的 root 组。

```bash
install -d -o root -g www -m 0750 /etc/xarchive-auth
umask 077
test -e /etc/xarchive-auth/users || htpasswd -cB /etc/xarchive-auth/users xarchive
chown root:www /etc/xarchive-auth/users
chmod 0640 /etc/xarchive-auth/users
```

`-c` 会重建文件，仅首次初始化时使用。以后改密运行 `htpasswd -B /etc/xarchive-auth/users xarchive`，再检查文件的属主、组和权限，同步更新 `.env` 并重启后台。参见 [htpasswd 用法](https://httpd.apache.org/docs/2.4/programs/htpasswd.html)和 [Nginx Basic 认证](https://nginx.org/en/docs/http/ngx_http_auth_basic_module.html)。

### 添加反向代理项目

1. 将域名的 DNS 记录指向服务器。配置完成前先限制访问来源，避免未保护的站点上线。
2. 在宝塔打开「网站 → 反向代理 → 添加反代」，进入「添加反向代理项目」。
3. 「域名」填 `archive.example.org`。「目标」选「URL地址」，填 `http://127.0.0.1:3000`。「发送域名(host)」填 `$http_host`，点击「确定」。
4. 在反代列表点击「SSL证书」，申请或部署该域名的有效证书，启用强制 HTTPS 和续期。若使用 HTTP 文件验证，确保验证路径仅用于证书验证，或改用 DNS 验证。
5. 打开该项目设置，关闭代理缓存和内容替换。在配置文件里保留宝塔原有的域名、证书和 HTTPS 跳转配置。入口详见[宝塔反向代理项目](https://docs.bt.cn/user-guide/site/reverse-proxy/)。

### 核对 Nginx 规则

以下片段位于该站点的 `server { ... }` 内。整站认证和两个拒绝规则与 `location /` 同级。若宝塔已生成 `location /` 或通过 `include` 引入它，请把相应指令合并进现有块，只保留一个根代理。不要给 `/api`、媒体或下载另建跳过认证的路径。

```nginx
if ($host != archive.example.org) { return 444; }
auth_basic "Private archive";
auth_basic_user_file /etc/xarchive-auth/users;
client_max_body_size 20m;

location = /api/private-fx { return 404; }
location ^~ /api/private-fx/ { return 404; }

location / {
    proxy_pass http://127.0.0.1:3000;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Host $http_host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header Forwarded "";
    proxy_set_header Origin $http_origin;
    proxy_set_header Authorization $http_authorization;
    proxy_set_header Range $http_range;
    proxy_set_header If-Range $http_if_range;
    proxy_cache off;
    proxy_buffering off;
    proxy_read_timeout 180s;
}
```

公网访问只允许配置的域名。让 Nginx 按实际连接覆盖转发头，保留浏览器提交的 Origin 和用户名密码。不要将所有请求的 Origin 强行写成可信域名。参考 [Nginx 反代请求头与缓冲](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)。

生产启动脚本会忽略 `ARCHIVE_TAILSCALE_HOSTS`，不改变机器上的 Tailscale 设置。公网禁用个人 Fx 登录态管理。需要该功能时使用受信任的本地管理入口，不能靠放开公网 `/api/private-fx` 解决。不要同时启动两套后台。

保存后用宝塔的 Nginx 配置检查功能，检查通过再重载。宝塔以后修改反代设置可能重写配置，变更后应重新验收。

## 6. 检查部署

以下命令只检查读取路径。使用 `GET /api/health` 检查数据库，`HEAD` 会跳过数据库查询。带 `-u xarchive` 的命令会提示输入密码，不要在用户名后附加密码，也不要加 `-k` 忽略证书错误。

```bash
curl -sS -o /dev/null -w '%{http_code}\n' https://archive.example.org/
curl -sS -o /dev/null -w '%{http_code}\n' https://archive.example.org/api/health
curl -sS -u xarchive -w '\n%{http_code}\n' https://archive.example.org/api/health
curl -sS -u xarchive -o /dev/null -w '%{http_code}\n' https://archive.example.org/api/private-fx/session
```

在允许访问的网络内，前两次应返回 `401`，第三次应返回 HTTP `200` 和 `{"status":"ok"}`，最后一次应返回 `404`。若未登录就读到页面或数据，立即限制站点访问并检查整站认证。登录后打开归档页面，检查已有帖子、视频拖动和离线包下载。健康检查只验证 API 和数据库，不能证明存储和上游抓取正常。

| 现象 | 优先检查 |
| --- | --- |
| 反复弹登录框或提示 401 | Nginx 登录名、用户文件权限、两边密码是否一致，以及 Authorization 是否透传 |
| 403 | HTTPS 域名、尾斜杠、Host、X-Forwarded-Host、X-Forwarded-Proto 和 Origin |
| 502 或 503 | 两个服务状态、项目路径、套接字权限。健康检查 503 时再核对数据库地址、权限和受信证书 |
| 页面能打开，媒体不能播放 | R2 访问权限、签名域名和密钥、是否重新构建、代理是否保留 Range |
| 队列不动或多次启动 | 后台日志、数据库连接和旧机器上的采集进程 |

```bash
journalctl -u xarchive-backend.service -u xarchive-web.service -n 80 --no-pager
```

仅在受保护的终端查看日志。分享故障信息前隐藏密码、数据库链接、令牌、签名媒体链接和个人数据。

### 意外中断后会怎样

systemd 负责开机启动及服务进程异常退出后的重启。后台内部单独检测 API 与队列线程。短暂断网时保留进度并重新连接，已保存的内容和排队任务仍在数据库中。若一个进程意外退出，进行中的任务可能要等原有租约过期后才能被接管。不要手动改任务表或再开一个后台。

通过 TCP 直连数据库的连接池在签出时会替换闲置超过 120 秒的连接。对于未设置相应超时的远端会话，仅在本服务连接上设置 12 秒锁等待、15 分钟事务内空闲、30 分钟普通空闲超时。这些设置不会改变全库配置。详见 [PostgreSQL 会话超时](https://www.postgresql.org/docs/current/runtime-config-client.html)。已有非零会话限制会保留。

若主机停机或休眠，站点在主机恢复前无法提供服务。单机重启也无法应对整台机器或存储永久丢失。请另存异地备份并定期做空库恢复演练。

## 迁移已有归档

1. **先停旧后台。** 等正在处理的任务写完。保留源机器和原始数据，确认新站正常后再处理旧环境。若正在使用本指南的服务，先停止前端，再停止后台。
2. **复用原数据库和原 R2 桶时**，新服务器填写相同的数据库、桶及签名配置，安全复制最新的删除日志、传输记录及需要保留的离线包。数据库已经包含帖子和队列状态，无需再导入 ZIP。使用本地媒体时还必须复制完整媒体目录。
3. **换空库或迁移本地数据库时**，在旧环境生成并校验归档备份，把备份和独立保存的最新删除日志安全传到新服务器。在新站完成第 3 节后、首次启动服务前，向空数据库和空媒体存储恢复。不要仅复制 PostgreSQL 数据目录或仅导入包内的 `database.dump`。详见[存储与恢复](../README.md#存储与恢复)。
4. 迁移后检查服务账号对持久目录的读写权限。不要复制本机的 `.runtime`、`.venv`、`web/node_modules` 或 `web/.next`。可选来源的密钥文件须另外安全迁移，按各自文档重新核对路径和权限。

| 持久数据 | 默认位置或配置 |
| --- | --- |
| 本地媒体 | `.state/media` 或 `ARCHIVE_MEDIA_ROOT` |
| 删除和排除记录 | `.state/exclusions` 或 `ARCHIVE_JOURNAL_DIR`，务必独立保管最新副本 |
| 中断传输记录 | `.state/transfers` 或 `ARCHIVE_INTENT_DIR`，与原数据库和原存储配套 |
| 离线包 | `.state/exports` 或 `ARCHIVE_EXPORT_DIR` |
| 配置和可选源状态 | 根目录 `.env` 及所启用功能对应的 `.state` 私有文件 |

### 在本指南的服务器上使用备份命令

单独运行 `worker.cli` 需给进程载入配置。下面的临时服务适用于本指南的 Linux 目录、账号和简单的 `KEY=value` 格式。请先在独立备份盘准备好只有 `xarchive` 可读写的目录，示例为 `/mnt/backup/xarchive`。参见 [systemd-run](https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html)。

```bash
archive_cli() {
    systemd-run --quiet --wait --pipe --collect \
      -p User=xarchive -p Group=xarchive -p UMask=0077 \
      -p WorkingDirectory=/opt/xarchive \
      -p EnvironmentFile=/opt/xarchive/.env \
      /opt/xarchive/.venv/bin/python -m worker.cli "$@"
}
```

在源服务器的同一终端生成并核验备份。每次选择新的文件名。若源端是本机开发环境，使用原环境的配置及 [README 的备份命令](../README.md#写入与校验)。直接运行 `python -m worker.cli` 不会读取根目录 `.env`，请先确保进程环境指向正确的数据库和存储。

```bash
archive_cli backup /mnt/backup/xarchive/archive-before-upgrade.zip
archive_cli verify-backup /mnt/backup/xarchive/archive-before-upgrade.zip
```

将最新删除日志目录单独复制为 `/mnt/backup/xarchive/latest-exclusions`。仅在目标为空并且确认需要恢复时，在目标服务器终端重新定义上述函数后执行以下命令。

```bash
archive_cli verify-backup /mnt/backup/xarchive/archive-before-upgrade.zip
archive_cli restore /mnt/backup/xarchive/archive-before-upgrade.zip \
  --journal /mnt/backup/xarchive/latest-exclusions
```

## 更新和回滚

1. 保留上一版源码包、配置、数据库备份、媒体和最新删除日志。安排维护窗口，先停前端再停后台，等任务收尾后做最后一次备份。
2. 在独立目录解压新源码，保留旧版本。核对新版配置项，将当前配置和持久目录接入新版，确保正在使用的数据只有一份。切换到 `/opt/xarchive` 后按第 3 节重新创建依赖并构建。改动媒体域名或其他构建配置也需要重新构建。
3. 若服务文件有变更，执行 `systemctl daemon-reload`。先启动后台再启动前端，重复第 6 节验收。

```bash
systemctl stop xarchive-web.service
systemctl stop xarchive-backend.service
# 在此完成备份、切换版本、安装依赖和构建。
systemctl start xarchive-backend.service
systemctl start xarchive-web.service
```

回滚前再次停止两个服务。若未执行不兼容的数据库迁移，切回旧版及其匹配的依赖和配置，保留当前数据。若数据库结构已不兼容，保留现场，先在独立空库和独立存储中恢复升级前备份，并应用**最新**删除日志。核对新增数据后再切换，避免覆盖升级后写入的归档。
