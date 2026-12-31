X Archive   /   离线阅读包                                      v1
================================================================
中文说明在前，English follows.

快速开始
--------
1. 请先完整解压到一个新文件夹。不要只取出 index.html，也不要直接在压缩包里打开。
2. 在浏览器中打开 index.html。手机上请先用文件管理器解压。若浏览器限制本地
   脚本，可将整个文件夹复制到电脑后打开。打开和搜索无需登录或联网。
3. 搜索正文或切换收藏、喜欢等集合。在列表底部点“加载更多”继续阅读。
   保持相对位置不变。移动阅读包时请移动整个文件夹。

本次快照
--------
生成时间（UTC）  {generatedAt}
时间线事件       {events}
独立媒体文件     {objects}
媒体总字节数     {mediaBytes}
未收录的附件     {missingAttachments}

内容以生成时有权访问的归档为准。转帖和原帖可能指向同一份文件，文件数和事件数
不必相等。未下载、无法验证或不可用的附件可能只有文字记录。回复可能仅保留原帖
编号。计数和状态是快照，不会随原站更新。这里不包含 X 登录凭据或可用于登录的会话。

文件索引
--------
index.html              离线阅读入口。配套文件为 reader.js、reader.css 和 data.js。
data/account.json       对应作者的基本资料。全库导出时此值为 null。
data/summary.json       生成时间、事件分类及附件统计。
events.jsonl            每行一条 UTF-8 JSON 事件，按时间倒序。请将 ID 当作字符串。
                        owner 是时间线所属账号，author 是原帖作者。replyTo 和 quoteId
                        指向关联帖。media 中的 url 为解压目录下的相对路径或 null。
objects/                文件名按 SHA-256 去重，可能含头像、图像、视频或投票选项图。
manifest.json           除清单自身外，各文件的相对路径和 SHA-256 校验值。
licenses/               离线阅读器附带的说明和许可。

校验与隐私
----------
解压时若出现 CRC 错误，请重新下载完整 ZIP。需要逐项核对时，计算解压后文件的
SHA-256，与 manifest.json 的 files 比对。校验可发现损坏，无法证明压缩包的来源。
打不开视频时，请尝试支持对应格式的本地播放器。此包未加密，可能包含受保护的
内容和个人标记。仅在可信设备上保存并妥善删除。站内下载过期不会删除已保存的副本。
这是本站归档的阅读副本，与 X 官方的数据下载格式并不完全相同。

X Archive   /   Offline reading copy                              v1
================================================================

Quick start
-----------
1. Extract the entire ZIP into a new folder. Opening only index.html inside
   the ZIP will leave the reader without its data and media.
2. Open index.html in a browser. If a phone restricts local scripts, move the
   whole folder to a computer. Reading and search work offline without login.
3. Search text, filter by likes or bookmarks, or load more at the bottom.
   Keep the folder structure intact when moving your copy.

Snapshot
--------
Created (UTC)          {generatedAt}
Timeline events        {events}
Unique media files     {objects}
Media bytes            {mediaBytes}
Missing attachments    {missingAttachments}

The snapshot covers archived events accessible when it was built. Several
events can share a file. Missing or unverified attachments can leave text
only. A reply may reference a parent by ID only. Counts and availability
are frozen. X login credentials and sessions are excluded.

File guide
----------
index.html              Reader with reader.js, reader.css and data.js.
data/account.json       Basic profile, or null for a full archive.
data/summary.json       Timestamp, counts by event type and media totals.
events.jsonl            UTF-8 JSON, one event per line, newest first. Treat
                        IDs as strings. owner identifies the timeline and
                        author identifies the creator. replyTo and quoteId
                        link related posts. Each media url is relative to the
                        root of the extracted folder or null.
objects/                SHA-256 named files including avatars and poll images.
manifest.json           SHA-256 per file, excluding the manifest itself.
licenses/               Reader credits, notices and licenses.

Integrity and Privacy
---------------------
Download again if extraction reports a CRC error. To check a file, compare
its SHA-256 with its entry under files in manifest.json. Checksums detect
damage but cannot authenticate the sender. If video playback fails, try a
local player supporting the format. This unencrypted copy may include
protected content and personal marks. Keep it private. Expiration of the
download does not remove copies already saved to your devices.
This site's reading format differs from the official X data download.
