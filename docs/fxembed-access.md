# 为私有 FxEmbed 配置 X 用户态

本项目的公开归档继续使用匿名的 `fxtw-api.kjch.net` 和 FxEmbed 提供的 `api.fxtwitter.com`。个人会话只为独立的私有 FxEmbed 准备。这条流程无需创建 X 开发者应用，无需开通 X 付费 API，也不用运行归档站的 `worker.private_x`。

## 在 WSL 填写一个文件

1. 打开 `~/projects/FxEmbed/private-x/credentials.json`。在 Windows 文件资源管理器中可以粘贴 `\\wsl.localhost\Ubuntu\home\kjch\projects\FxEmbed\private-x`。新安装缺少模板时，在 FxEmbed 目录运行 `npm run credentials:private -- init`。重复运行会保留已有文件。
2. 在 Chrome 用自己的 X 账号登录 [x.com](https://x.com/)，确认当前账号正确。按 F12，在「应用 / Application → 存储 / Storage → Cookie → https://x.com」下按名称筛选。仅在本机填写同一会话的两个值。参见 [Chrome 开发者工具说明](https://developer.chrome.com/docs/devtools/application/cookies) 和 [FxEmbed 凭据定义](https://docs.fxembed.com/deployment/credentials/)。
3. 保留 JSON 的双引号和逗号。填写下表三个字符串，正常账号的最后一项保留布尔值 `false`。

| 模板字段 | 填写内容 |
| --- | --- |
| `username` | 账号的用户名，去掉开头的 @，不要填昵称、邮箱或密码 |
| `authToken` | 名为 `auth_token` 的 Cookie 的 Value 列 |
| `csrfToken` | 名为 `ct0` 的 Cookie 的 Value 列，最后一个字符是数字 0 |
| `suspended` | 正常账号保持 `false`。这是账号状态标记，不能当作停用开关 |

**这两个会话值相当敏感。** 不要发到聊天、截图、URL、命令行或远程仓库。只填值，省略 Cookie 名和等号。找不到时确认浏览器当前站点和账号，切勿填写其他人的会话。若会话泄露，请在 X 终止该会话。

## 离线检查和加密

在 WSL 执行以下命令。检查和加密都不会访问 X 或上传文件。

```bash
cd ~/projects/FxEmbed
npm run credentials:private -- check
npm run credentials:private -- encrypt
```

这个本地命令复用 FxEmbed 的加密实现。它在 `private-x/` 生成 `credentials.enc.json` 和 `.credential-key`，密钥不打印，原始 `credentials.json` 仍是明文。私有目录权限为 700，三个文件均为 600，已排除在 Git 与 Docker 构建上下文之外。更新会话时重新填写、检查、加密，然后重新构建私有实例。加密后仍须妥善保管明文和密钥。

**到此只完成本机准备。** 检查通过只说明字段格式正确。未部署前不会使用你的账号。请勿将三个文件复制到当前公开 FxEmbed 仓库根目录，也不要将密钥配置给 `fxtw-api`。公开构建默认会打包根目录的密文。

**先在 X 确认当前账号确实能看到目标帖子。** 受保护账号需对方批准关注或已授权查看。即使网页可见，接口也可能拒绝访问。不要把私有查询交给其他账号或公开来源重试。

## 公开域名上的参数

在自建域名的 `/2/status/{帖子ID}` 或 `/2/conversation/{帖子ID}` 后加 `?fallback=fxembed`，表示本次允许自建接口在返回 404 或 500 时向官方公开会话接口补查。有其他查询参数时用 `&fallback=fxembed`。这会发送帖子 ID 和适用的排序、翻页参数。响应头 `X-FxEmbed-Source` 可用于辨认实际来源。

这是本项目给公开 Worker 加的回退开关。知道这个参数的任何人都能使用它，不能用它验证身份。当前 [FxEmbed 公共 API](https://docs.fxembed.com/api/twitter/) 没有按访客切换个人 X 登录态的签名后缀。不要把令牌、密钥或 Cookie 放在 URL 里。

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
6. **单独限速并验证。** 私有入口需在服务端另设低频限制，不接入公开双源队列。当前账号代理有内部重试，先限制为单次尝试，再对个人会话设置独立低频限制。公开队列的限速不会自动约束账号代理。先用自己发布的内容确认流程。Access 拒绝、X 无权访问或内容不可用时停止，429 按上游要求等待。停用时先撤销 Access 令牌，再移除私有实例的账号配置并撤销对应的 X 授权。

### 私有实例的构建顺序

以下是后续发布步骤。只在独立私有目录操作，先完成上面的访问控制、限速和拒绝测试。这里假设新实例的名称为 `fx-private`，使用独立的配置文件 `wrangler.private.toml`。已有公开实例保持不变。

1. 在独立私有工作目录准备项目依赖、`.env` 和 `wrangler.private.toml`。将 `~/projects/FxEmbed/private-x/credentials.enc.json` 以 600 权限放到私有工作目录根部，勿复制明文或密钥。检查 Git 忽略规则，确认不会提交密文。
2. 在私有工作目录运行 `npm run build:atmosphere` 和 `npm run build-local`。FxEmbed 将密文编入脚本，单独上传 R2 不会替换已部署的内容。
3. 核实 Cloudflare 账号、Worker 名与访问控制。下列命令会更新私有实例。密钥通过标准输入传给 [Worker Secret](https://developers.cloudflare.com/workers/configuration/secrets/)，不要粘贴到聊天或命令行参数中。

```bash
set +x
npx wrangler secret put CREDENTIAL_KEY --config wrangler.private.toml --name fx-private < ~/projects/FxEmbed/private-x/.credential-key
npx wrangler deploy --no-bundle --config wrangler.private.toml --name fx-private
```

4. 检查匿名、错误令牌和过期令牌均无法获取帖子。从获准访问的后端只测试一条自己发布的帖子。确认响应不进入公开缓存、公共归档和公开回退。当前站点没有可切换个人账号的 `?private=1` 或 `?sig=...` 参数。
