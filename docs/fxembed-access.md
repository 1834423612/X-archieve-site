# 用本机 FxEmbed 手动查询受保护账号

普通采集仍使用匿名的 `fxtw-api.kjch.net` 和 `api.fxtwitter.com`。个人会话仅供 WSL 本机的 FxEmbed 工具使用，不上传到公开 Worker，不使用 X 付费开发者 API。**帖子和媒体归入现有备份站。能访问本站的所有人都能查看和导出，包括经已配置的 Tailscale 地址访问的人。** 账号名旁的锁表示 X 上的保护状态，不提供站内访问控制。

## 站内操作

1. 在[抓取管理](http://localhost:3000/crawl)提交账号或帖子链接。只有来源明确返回受保护或需要登录时，才会列入「需登录」。普通 500、超时、查无此帖和来源限流不触发个人会话。
2. 选中目标，填入本机管理码 `~/projects/X-archieve-site/.state/private-fx/access-code.txt`。只在可信的本站页面输入管理码。不要在页面输入 X 会话、密码或密钥。管理码只用于发起查询。
3. 检查目标和可见性，勾选确认，点「确认查询一次」。缺少账号 ID 时先点「验证账号」，成功后再单独查询时间线。一页最多 20 条目标账号的帖子或回复。翻下一页仍需手动确认。单帖只读取指定帖子。页面刷新、自动队列和公开重试都不会使用个人会话。
4. 在作者页或帖子详情查看结果。主页、搜索、媒体库、去重、删除排除和离线包沿用普通归档规则。原图、视频等走现有下载队列，下载器不接收会话。缺少可用媒体链接或 CDN 拒绝时，归档保留可读的部分。只有明确的保护证据才显示锁。

个人会话只使用当前账号已获授权的可见范围，参见 [X 受保护帖子说明](https://help.x.com/en/safety-and-security/public-and-protected-posts)。来源拒绝时，不能保证取回受保护内容。请勿在对外公开的站点上启用个人会话。

## 请求预算和暂停

每次手动确认最多发一个请求，不自动重试、不跟随重定向、不切换其他来源。所有目标和设备共享一个查询名额。一个请求完成后至少等 2.4 秒，滚动 60 秒、1 小时、24 小时上限分别为 25、1,200、3,000 次。等待时新点击会直接拒绝，不会积压到后面执行。

需要绑定账号 ID 时，每个目标用户名首次「验证账号」不计入三个窗口。系统忽略用户名大小写，跨任务和重启只免计一次。首次验证失败仍用掉这次免计机会。之后的重试、单帖查询和时间线分页在发出前记账，失败也计入。已知 ID 的账号可直接查询时间线，不需要绑定步骤。验证时仍执行串行、间隔、来源冷却和会话保护规则。离线检查和读取已存归档始终不消耗额度。

[FxEmbed 凭据说明](https://docs.fxembed.com/deployment/credentials/)没有承诺个人账号的安全请求频率。这些数值是项目设置的上限。实际可用量可能更低。来源返回 429、额度归零、通用 403、安全验证或要求等待时至少暂停 24 小时，来源要求更长时按更长时间执行。明确的单目标无权查看只结束本次读取。401 会停用当前密文，更新会话并重新加密后方可继续。官方公开源仍在全局冷却时也不能使用个人会话。

## 初次安装和更换会话

### 在 WSL 填写一个文件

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

### 离线检查和加密

在 WSL 执行以下命令。检查和加密都不会访问 X 或上传文件。

```bash
cd ~/projects/FxEmbed
npm run credentials:private -- check
npm run credentials:private -- encrypt
```

这个本地命令复用 FxEmbed 的加密实现。它在 `private-x/` 生成 `credentials.enc.json` 和 `.credential-key`，密钥不打印，原始 `credentials.json` 仍是明文。私有目录权限为 700，三个文件均为 600，已排除在 Git 与 Docker 构建上下文之外。更新会话时重新填写、检查、加密，无需重新部署公开 Worker。加密后仍须妥善保管明文和密钥。

### 构建并启用

两个仓库应在同一 WSL 用户的 `~/projects` 下。使用与项目相同的 Node.js 环境。初次安装时先按两个项目各自的说明安装依赖。以下命令仅做本机构建、离线验证和启用，不验证真实会话在 X 上是否仍有效。

```bash
cd ~/projects/FxEmbed
npm run build:private
node tools/private-read.mjs --check
cd ~/projects/X-archieve-site
.venv/bin/python -m worker.private_fx enable
```

使用项目原有启动命令运行服务。无需另开端口。更新 FxEmbed 源码后重新构建。仅更新会话时运行上面的检查、加密和离线验证即可，后续请求会读取新密文。切勿把个人会话文件复制到公开构建目录，或把密钥交给公开 Worker。

随时可在归档站目录运行 `.venv/bin/python -m worker.private_fx disable` 关掉查询。已归档内容和请求记录保留。管理码泄露时先停用，将原管理码文件移出原位置并安全保管，再运行启用命令生成新码。若 X 会话本身泄露，先在 X 终止会话。

## 公开域名上的参数

在自建域名的 `/2/status/{帖子ID}` 或 `/2/conversation/{帖子ID}` 后加 `?fallback=fxembed`，表示本次允许自建接口在返回 404 或 500 时向官方公开会话接口补查。有其他查询参数时用 `&fallback=fxembed`。这会发送帖子 ID 和适用的排序、翻页参数。响应头 `X-FxEmbed-Source` 可用于辨认实际来源。

这是本项目给公开 Worker 加的回退开关。知道这个参数的任何人都能使用它，不能用它验证身份。当前 [FxEmbed 公共 API](https://docs.fxembed.com/api/twitter/) 没有按访客切换个人 X 登录态的签名后缀。不要把令牌、密钥或 Cookie 放在 URL 里。
