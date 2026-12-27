# 公开查询和个人授权怎么选

| 用途 | 入口 | 当前状态 |
| --- | --- | --- |
| 日常公开归档 | `fxtw-api.kjch.net`、`api.fxtwitter.com` | 无需个人登录 |
| 偶尔查询自己有权看的受保护内容 | WSL 本机的 `worker.private_x` | 已有工具，默认关闭，读取可能收费 |
| 仅允许自己的后端访问私有 FxEmbed | 独立 Worker 和 Cloudflare Access | 以下是配置方案，尚未部署或接入归档队列 |

**先在 X 确认当前账号确实能看到目标帖子。** 对于受保护账号，需要对方已批准关注或你本来就有访问权限。即使网页可见，接口也可能拒绝访问。遇到拒绝就停止，不把目标交给其他账号或公开来源重试。

## 公开域名上的参数

在自建域名的 `/2/status/{帖子ID}` 或 `/2/conversation/{帖子ID}` 后加 `?fallback=fxembed`，表示本次允许自建接口在返回 404 或 500 时向官方公开会话接口补查。有其他查询参数时用 `&fallback=fxembed`。这会发送帖子 ID 和适用的排序、翻页参数。响应头 `X-FxEmbed-Source` 可用于辨认实际来源。

这是本项目给公开 Worker 加的回退开关。知道这个参数的任何人都能使用它，不能用它验证身份。当前 [FxEmbed 公共 API](https://docs.fxembed.com/api/twitter/) 没有按访客切换个人 X 登录态的签名后缀。不要把令牌、密钥或 Cookie 放在 URL 里。

## 使用本机只读 OAuth（推荐）

1. 进入 [X Developer Console](https://developer.x.com/)，创建或选择应用，检查[当前计费和预算上限](https://docs.x.com/x-api/getting-started/pricing)。仅配置和检查本地状态时，不用执行读取命令。
2. 在应用的用户认证设置中启用 [OAuth 2.0 授权码与 PKCE](https://docs.x.com/fundamentals/authentication/oauth-2-0/authorization-code)。选择公共客户端（Native App），设为只读。回调地址精确填写 `http://127.0.0.1:8766/callback`，末尾不加斜杠。复制 OAuth 2.0 **Client ID**，本工具无需 Client Secret。
3. 在 WSL 中执行以下命令，将占位符替换为 Client ID。

   ```bash
   cd ~/projects/X-archieve-site
   .venv/bin/python -m worker.private_x status
   .venv/bin/python -m worker.private_x login --client-id '你的公开ClientID'
   ```

4. 在同一台电脑上打开终端显示的授权地址，确认 X 账号及 `tweet.read users.read` 两项权限。三分钟内完成回调，回到终端再次运行 `status` 核对有效期。8766 仅供登录时临时回调，网站仍用 3000。
5. **仅在接受本次可能产生的费用后**，选择下面一条。单帖用链接中 `/status/` 后的数字，时间线用数字用户 ID，不能填 @用户名。

   ```bash
   .venv/bin/python -m worker.private_x post '数字帖子ID' --allow-billable-read
   .venv/bin/python -m worker.private_x timeline '数字用户ID' --allow-billable-read
   ```

6. 查看终端打印的结果路径。工具只保存本地 JSON 和媒体链接，时间线最多取一页 5 条。结果和授权保存在 `.state/private-x/`，不自动入库、不传给公开 Worker 或 R2。文件为明文，请勿分享或打包整个目录。
7. 完成后运行 `.venv/bin/python -m worker.private_x logout` 删除本机令牌。如需撤销应用权限，在 X 的「已连接的应用」中撤销。

本机令牌有效期最多约两小时。单帖和时间线合计每 5 分钟最多尝试 1 次，滚动 24 小时最多 6 次，失败也计数。遇到 429 会延长等待，不自动重试。详见[本机只读工具说明](private-x.md)。

## 部署独立的私有 FxEmbed（可选）

[FxEmbed 自托管](https://docs.fxembed.com/deployment/)的[账号凭据](https://docs.fxembed.com/deployment/credentials/)由整个实例使用。Cloudflare Access 决定谁能调用这个实例，X 决定该账号能看什么。两层授权彼此独立。**现有公开 Worker 保持匿名，不要向它添加个人账号。**

1. **隔离入口。** 在独立目录和构建流程中使用新的 Worker 名与专用域名，例如 `fx-private.example.com`（示例，需替换）。先部署无账号的测试版本。在私有实例的[构建配置](https://docs.fxembed.com/deployment/configuration/)中，将 `API_HOST_LIST` 仅设为这个主机名，设置 `API_CACHE_ENABLED=false`。在其 Wrangler 配置中明确关闭 [`workers_dev`](https://developers.cloudflare.com/workers/configuration/routing/workers-dev/) 和 [`preview_urls`](https://developers.cloudflare.com/workers/versions-and-deployments/version-urls/)，排查其他路由和公开别名。
2. **创建专用服务令牌。** 在 Cloudflare 控制台选择「Zero Trust → Access controls → Service credentials → Service Tokens → Create Service Token」。设置名称和期限，把生成的 Client ID 和仅显示一次的 Client Secret 保存在调用端的后端密钥存储中。不要放进网页代码。这两项与 X 的 Client ID 无关。
3. **绑定访问策略。** 在「Access controls → Applications → Create new application」选择 [Self-hosted and private](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/)，添加专用主机名，覆盖所有路径。创建 [Service Auth 策略](https://developers.cloudflare.com/cloudflare-one/access-controls/policies/)，在 Include 中选择 Service Token 并仅指定上一步的令牌。不添加 Bypass、公开路径或允许任意令牌的规则。
4. **验证访问边界。** 在 Worker 入口[校验 Access JWT](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/) 的签名、签发方、应用 AUD 和有效期。只允许必要的只读路径。禁用对公开来源的回退和共享缓存，返回 `Cache-Control: private, no-store`。避免记录请求头、正文或完整 URL。后端每次请求都带下列[服务令牌请求头](https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/)，禁止转发到上游。

   ```http
   GET /2/status/20 HTTP/1.1
   Host: fx-private.example.com
   CF-Access-Client-Id: <专用服务令牌ID>
   CF-Access-Client-Secret: <专用服务令牌密钥>
   ```

   用公开样例验证无令牌、错误令牌和其他域名均不能取得 API 数据，正确令牌才可到达应用。不要自动跟随登录跳转。任何一次未授权访问能读到正文，都应先停下修复。
5. **最后才考虑接入账号。** 仅在已有合法授权、符合 FxEmbed 要求的凭据时继续。官方流程由 `credentials.json` 生成加密的 `credentials.enc.json`，构建时嵌入私有 Worker。将匹配的 `CREDENTIAL_KEY` 保存为该 Worker 独享的 [Secret](https://developers.cloudflare.com/workers/configuration/secrets/)。更换凭据后要重新构建并部署私有实例。仅更新 R2 文件或 Secret 不会替换构建中的凭据包。本机 OAuth 工具生成的令牌不能直接填入该格式。
6. **单独限速并验证。** 私有入口需在服务端另设低频限制，不接入公开双源队列。本机工具的限额不会自动约束 Worker。先用自己发布的内容确认流程。Access 拒绝、X 无权访问或内容不可用时停止，429 按上游要求等待。停用时先撤销 Access 令牌，再移除私有实例的账号配置并撤销对应的 X 授权。

### 私有实例的构建顺序

下面的命令只适用于第 4 步已验证通过的**独立私有实例**。不要在当前公开部署目录直接执行，也不要把私有实例写入归档站的 `FXEMBED_PROFILE_ORIGIN` 或 `FXEMBED_SECONDARY_ORIGIN`。普通的公开回退参数不会检查身份。

1. 在独立工作目录准备项目依赖及 `wrangler.private.toml`。确认 Worker 名、Cloudflare 账户和唯一私有域名。以 `fx-private` 为例，固定 `name = "fx-private"`、`main = "./dist/worker.js"`、`workers_dev = false`、`preview_urls = false`。若要按下方命令手动构建，请移除示例配置中的自动构建段，防止部署时重复构建。先以匿名版测试拒绝策略，确认不存在可直接访问的备用入口。
2. 运行 `umask 077`。仅在此前提下按 [FxEmbed 凭据格式](https://docs.fxembed.com/deployment/credentials/) 准备自己已获授权的 `credentials.json`。文件顶层是 `twitter.accounts` 数组，每个账号使用 `username`、`authToken`、`csrfToken`，可选 `suspended`。这些是敏感的会话凭据，不要发给他人、粘贴到聊天或写进命令行。官方 OAuth 令牌和 Cloudflare 服务令牌均不能代替这些字段。若不希望维护网页会话凭据，请用上方的本机 OAuth 方案。
3. 检查 `git check-ignore credentials.json credentials.enc.json .credential-key` 能列出这三个文件，并且 `git ls-files -- credentials.json credentials.enc.json .credential-key` 没有输出。以下命令使用当前仓库的 npm 脚本。首次加密时工具会生成并打印密钥，故关闭命令跟踪并丢弃标准输出。

   ```bash
   set -eu
   set +x
   umask 077
   chmod 600 credentials.json
   npm run credentials:encrypt >/dev/null
   chmod 600 .credential-key credentials.enc.json
   test -s .credential-key
   test -s credentials.enc.json
   npm run build:atmosphere
   npm run build-local
   ```

4. 确认上述私有构建仍包含 Access 验证、只读路径和限速。用 `npx wrangler whoami` 核对账户。下面两条命令会更新线上私有实例。[写入 Worker Secret](https://developers.cloudflare.com/workers/configuration/secrets/) 自身也会发布版本。保持 Access 策略生效，凭据加密密钥只通过标准输入传入。

   ```bash
   npx wrangler secret put CREDENTIAL_KEY --config wrangler.private.toml --name fx-private < .credential-key
   npx wrangler deploy --no-bundle --config wrangler.private.toml --name fx-private
   ```

5. 再次检查匿名请求、错误令牌和过期令牌均失败。使用正确服务令牌，从自己的后端发起一次本人账号可见的测试请求。核对没有共享缓存和公共回退。创建账号凭据包不需要把文件放进现有媒体桶。按密钥管理要求保管或清理本地明文，避免 Git、CI 日志、备份同步工具收录。

**访问权限的边界**　网页上有权查看不代表 FxEmbed 一定能返回受保护内容。若还有 X 的权限拒绝、账号限制或上游错误，保留失败状态。当前站点不接受 `?private=1`、`?sig=...` 等参数来调用个人账号。
