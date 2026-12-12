# 代码逻辑与本地接口

## 流程与进程

```text
正常授权网站接口 → 帖子/视频快照 → SQLite 归档及版本事件
                              ├→ 原图下载 → 本地图片
                              ├→ QQ 通知队列 → 官方消息确认
                              └→ 视频任务 → HLS + 音轨 → 完整 MP4 → QQ 分片上传 → 消息确认
```

监督进程管理采集及网页、QQ 连接及发送、独立视频下载进程。下载不阻塞采集轮询，QQ 按队列顺序发送；未配置 QQ 时仍可单独运行本机归档。

## 采集与归档

`client.py` 读取网站自己的 `/api/tradingx-posts`，不调用 X/Twitter API。会员令牌只发送给固定原站 HTTPS 来源，禁止携带凭据跟随重定向。未解锁时保存实际元信息，模糊占位文字不视作正文。

`store.py` 按帖子 ID 保存当前及历史版本。新帖产生 `new_post`，可读正文或配图 ID 有实质变化时产生 `updated`。比较时折叠连续空白，忽略图片顺序、缩略图、计数、编辑时间和长度变化。归档仍保留原文。通知按版本 ID 读取对应快照，避免同秒编辑串版。

同一轮有 6 篇及以上旧帖编辑时，保留版本并在面板记录一条 `batch_filtered`，不群发编辑通知。同轮出现 6 个及以上陌生 ID 时，帖子和视频分别比较原站创建时间，只将比已有记录最新创建时间更晚的项目当作新发布。旧记录或无法判定时间的记录静默收录。已有归档为空时不会启用此时间过滤。多页全部成功才提交，目录缺席不直接当删除。默认最多 10 页，覆盖不足会标记；两轮之间出现又删除的内容可能遗漏。

`images.py` 使用授权图片接口下载原图，记录 SHA256、大小及状态，失败退避重试；每轮最多 20 张、单张上限 20 MiB。目录 700、文件 600，相同图片复用。

`auth.py` 提供一次性密码登录或令牌导入，密码不落盘。权限失效时历史正文仍保留并标为旧缓存，不冒充当前版本；目前无密码自动续期。

## 视频

`videos.py` 检查已发布且可播放的目录，使用真实课程 ID，期数只展示。初次建基线，新视频产生 `video_new`，后续标题、时长、简介及播放源修改只更新目录。旧配置可继续包含 `video_updated`，该事件不再推送或自动下载。若新发布时只有外链，首次获得站内播放源时用 `video_stream_ready` 补齐下载及摘要，不重复发文字提醒。基线视频和同轮 6 条及以上批量转换的旧链接不会自动补下载。

`video_downloads.py` 消费目录和明确手动下载事件，首次开启跳过历史。正常会员播放接口取得临时播放信息，签名仅写入任务私有临时清单，结束删除，不进进程参数、日志或状态响应。播放/分片 URL 限制 HTTPS 来源，网站会员令牌不发给 QQ。

选择估算适合发送的最高档画质（最多 1080P），FFmpeg 合并音轨、FFprobe 验证时长和音轨，再保存 MP4、SHA256 和完成事件。超过 195 MB 尝试压缩，仍超限或不完整则失败，不发送截断文件。相同课程的自动下载只建一次任务。手动请求复用仍在执行或等待重试的任务，同课程同视频源复用缓存。

网络故障、HTTP 408、429 及 5xx 的任务级重试间隔为 2、4、8、16、32 分钟。若服务端要求更久，遵守 `Retry-After`。首次失败加 5 次重试均失败后，任务进入 `exhausted`，可手动重新请求。该计数独立保存，不改变会员认证失败的退避方式。分片仍有独立的短时重试。重启时恢复中断任务，将旧 `video_updated` 产生的未完成下载和待发消息标为 `cancelled`，保留已发送回执。

`video_download_jobs` 保存任务，`video_files` 保存元数据，字节在 `data/videos/`。物理文件用归档键，展示和发送名按期数与标题生成。

## QQ

`qq_push.py` 使用 `https://api.bot.qq.com`。首次配置隐藏输入 AppSecret，本机文件 600，绑定前 `enabled: false`。监听器只处理一次性绑定指令，不归档其他群聊天。验证后保存平台 OpenID 并启用，数字群号不能直接作为 OpenID。

面板统一显示“机器人对话框”，`/api/qq/status` 使用目标脱敏模式，不返回群名、群号和绑定指令。管理员可在本机终端用 `qq status` 查看完整目标并取得绑定指令；这一展示脱敏不改变实际群绑定或投递方式。

`video_delivery.py` 按接收目标和视频 ID 判断 QQ 和 Telegram 是否已排过同一条新视频通知。文件入队前检查原始事件、归档键和 SHA256，避免相同文件通过不同来源重复发送。`qq_outbox` 持久化排队，事件分段去重，同群同图片去重。正文编辑不重复发送未变更媒体，新增配图可补发。先在本机保存媒体，再上传 QQ，不发送会员资源签名。

大文件使用官方分片接口，COS 上传不携带 QQ 或会员令牌，兼容 0/1 起始分片编号；超过 30 MB 的 MP4 使用文件卡片。收到消息 ID 才记为已发，群文件到期不删除本机缓存。

正文和图片明确失败暂停队列；视频文件明确上传失败单独保留，不阻止后续文字。发送超时、进程中断、缺少消息 ID 等标为 `uncertain` 并暂停，必须先核对群消息再决定重试。下载退避和发送结果确认是不同阶段。

## Telegram 可选通道

`telegram_push.py` 以独立的 `telegram_outbox`、游标及目标指纹消费同一套归档事件，与 QQ 的去重、暂停和重试状态隔离。默认关闭，不读取 QQ 绑定；Token 和 Chat ID 均由使用者在本机配置，网页仅返回脱敏状态。初始化不请求 Telegram，后台出站无需 Webhook 或 getUpdates。

首次启用建立事件基线，并以事件下限过滤此前完成的视频，避免补发旧归档。之后只处理新事件及其就绪媒体。视频下载是否启用由 QQ 或启用的 Telegram 视频开关共同决定；TG 单独使用时也能拉起下载进程。发送文本、原图文件、云端大小限制内的 MP4，超限时单独记录链接通知。

HTTP 429 尊重 retry_after；超时、5xx、缺少消息 ID 等不确定结果暂停 TG，发送中断重启后标为 uncertain。目标指纹变化暂停而不转投旧队列。Token 只用于固定 Telegram HTTPS API URL，异常不回显 URL 或远端描述；媒体用流式 multipart，不附带会员凭据。当前仅有离线模拟测试，使用者需另行验证真实服务。

## 本机接口

只监听 `127.0.0.1`，校验 Host/端口及登录 Origin/CSRF，没有公共账号系统。服务器用相同端口的 SSH 隧道访问。

| 接口 | 用途 |
| --- | --- |
| `/api/status` | 采集、权限、覆盖范围和计划 |
| `/api/posts?limit=50` | 当前归档及明确标记的旧缓存 |
| `/api/images/status`、`/api/images/归档键` | 原图状态和本地原图 |
| `/api/videos/status`、`/api/videos?limit=10` | 目录、下载进度及最新文件 |
| `/api/video-files/归档键` | MP4，支持 Range 和可读保存名 |
| `/api/qq/status` | 当前 QQ 连接、绑定和队列 |
| `/api/telegram/status` | 默认关闭的可选 Telegram 状态，脱敏 Chat ID/话题，无 Token |
| `/api/events?after=0&limit=100` | 从指定游标之后读取事件 |
| `/api/revisions?id=3` | 指定帖子的观测版本 |
| `/healthz` | 采集新鲜且最近无错时 200，否则 503 |
| `GET /api/auth/session` | 登录表单防伪令牌 |
| `POST /api/auth/login` | 原站登录、保存令牌和验证，不返回令牌 |

事件消费者按最后 ID 继续翻页直到空列表。`healthy` 不单独证明会员正文、QQ 送达或进程存活；分别查看 doctor、qq status、service status。

JSONL/CSV 使用 export 导出，不覆盖已有文件，CSV 转义潜在公式前缀。SQLite 使用 WAL，停机复制完整数据目录或用 backup API 备份。日志轮转、轮次保留最近 1,000 次；正文版本、事件及媒体目前长期保留。

接口来源：[时间线前端](https://wall-street-skill.com/src/lib/tradingx.js)、[授权请求](https://wall-street-skill.com/src/lib/api.js)、[网站前端](https://wall-street-skill.com/src/main.js)、[QQ 富媒体](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_files.post.html)、[QQ 分片准备](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_id_upload_prepare.post.html)。站内接口无公开稳定性承诺，升级后需验证。
