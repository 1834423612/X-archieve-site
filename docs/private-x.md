# 本机按需读取 X 官方 API

这个工具默认关闭。它只在 WSL 终端运行，不给网站增加接口，也不参与后台同步、失败回退或正式入库。无需改项目的 `.env`。单独运行 `status`、`logout` 或不带参数的命令都不会访问网络。

**读取可能收费。** X 按使用量计费，一次时间线请求可能返回多条计费资源。先在 [X Developer Console](https://developer.x.com/) 检查当前单价、余额和支出上限，按需关闭自动充值。工具不会购买积分或检查余额。仅需检查配置时，不要运行带 `--allow-billable-read` 的命令。详见 [X API 计费说明](https://docs.x.com/x-api/getting-started/pricing)。

## 一次性配置

1. 在 X 开发者控制台为你的应用启用 OAuth 2.0，选 **Native App** 公共客户端，使用只读权限。
2. 将回调地址精确填写为 `http://127.0.0.1:8766/callback`，不要增加结尾斜杠。保留本地回调，不需要域名、隧道或公网端口。
3. 找到 OAuth 2.0 的 **Client ID**。不需要 Client Secret、用户密码、浏览器 Cookie 或手动粘贴访问令牌。

工具按 [官方授权码与 PKCE 文档](https://docs.x.com/fundamentals/authentication/oauth-2-0/authorization-code) 和 [公共客户端令牌交换流程](https://docs.x.com/fundamentals/authentication/oauth-2-0/user-access-token) 请求 `tweet.read users.read`。每次登录生成新的随机 state 和 S256 校验值，不申请写权限、私信或离线续期。

## 登录和退出

在 WSL 的项目目录运行以下命令。第一条仅检查本地授权和限额。

```bash
cd ~/projects/X-archieve-site
.venv/bin/python -m worker.private_x status
.venv/bin/python -m worker.private_x login --client-id '替换成你的公开ClientID'
```

登录命令只在 `127.0.0.1:8766` 监听最多三分钟。用同一台电脑的浏览器打开终端显示的 X 链接，核对应用、账号和权限，再在 X 页面确认。收到回调后回到终端查看登录结果。不要转发授权链接或回调地址中的参数。端口被占用或浏览器无法连接时，可按 Ctrl+C 停止，检查本机 WSL 回环访问和回调地址后重新登录。

授权成功不会自动查帖。工具最多使用令牌两小时，并在有效期结束前 30 秒停用。再次运行时会清理已过期的令牌。随时可运行以下命令删除本地令牌，保留已保存的结果和限额记录。

```bash
.venv/bin/python -m worker.private_x logout
```

`logout` 不会联系 X。如需提前撤销 X 端的授权，在 X 的「设置和隐私 → 安全和账号访问 → 应用和会话 → 已连接的应用」中撤销。参见 [X 帮助中心的应用授权说明](https://help.x.com/en/managing-your-account/connect-or-revoke-access-to-third-party-apps)。

## 仅在同意本次费用后读取

下面两条命令任选一条。替换引号中的占位符。**每次**均须完整输入确认参数。

```bash
.venv/bin/python -m worker.private_x post '替换为数字帖子ID' --allow-billable-read
.venv/bin/python -m worker.private_x timeline '替换为数字用户UID' --allow-billable-read
```

- [单帖](https://docs.x.com/x-api/posts/get-post-by-id)使用链接中 `/status/` 后面的数字。只请求这条帖子，不向外展开引用和评论树。
- [用户帖子](https://docs.x.com/x-api/users/get-posts)使用已知数字 UID，不接受用户名或主页链接。仅请求最新一页，取最小页大小 5，不会继续翻页或额外查询用户。
- 两种请求共用一份限额。每 5 分钟最多尝试 1 次，滚动 24 小时最多 6 次。发出请求前即计数，失败、中断、重新登录也不会重置计数。遇到 429 会结合 Retry-After 和重置时间延长等待，不自动重试。通过 `status` 查看 UTC 时间。详见 [官方限流说明](https://docs.x.com/x-api/fundamentals/rate-limits)。
- 只向 `api.x.com` 发送令牌和请求，不跟随重定向，不向 FxEmbed、代理、R2 或其他服务转发。权限不足、配额不足或没有可用内容时停止。

## 结果与隐私

终端仅显示结果路径和计数。文件位于项目的 `.state/private-x/`。目录权限为 `0700`，JSON 文件权限为 `0600`，已由仓库的 `.gitignore` 忽略。这些文件是明文，拥有同一系统账户权限的程序仍可读取。请勿公开、上传或打包整个目录，尤其是 `token.json`。

- `post-*.json` 和 `timeline-*.json` 存放指定范围的正文、作者 ID、发布时间、可见互动指标及对应媒体链接。缺失的媒体保留键名并标记 `url: null`。`error_count` 大于零表示接口返回了部分错误。`has_next_page` 只说明来源还有后续页面。
- 照片优先使用原图参数。视频选取接口返回的最高码率 MP4，找不到 MP4 时保留可用的 HLS 播放列表。只保存链接，不下载媒体文件，不保证链接长期有效。字段说明见 [X 数据字典](https://docs.x.com/x-api/fundamentals/data-dictionary)。
- `quota.json` 记录本机尝试和等待时间。工具不会把这些本地结果同步到网站或云端。请仅保存你有权访问和使用的内容。
