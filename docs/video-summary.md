# 华尔街视频 GPT 摘要

新视频通过下载校验后进入摘要队列。FFmpeg 抽取音轨，本机 Whisper 生成带时间戳的转录，Sub2API 的 GPT 模型整理作者观点。Telegram 先发速读消息，再附上 Markdown 章节笔记。

## 服务器配置

安装可运行的 CPU 版 `whisper-cli` 和支持中文的多语言模型。Whisper 的动态库可以放在可执行文件旁边。摘要服务需要视频下载器处于运行中。

通过 `./monitor telegram configure` 配置接收私聊。如果只发摘要，在 `telegram_bot.json` 里设定 `enabled: true`、`events: []`、`send_video_files: false`。配置与已有 Telegram 目标对应。

在权限为 `0600` 的 `secrets/video_summary.json` 中配置 `model`、`api_key`、`whisper` 和 `whisper_model`。模型名以 `gpt-` 开头，API Key 来自 Sub2API 的 GPT 分组，两项 Whisper 路径为绝对路径。摘要通过本机 `127.0.0.1:18080` 的 `/v1/chat/completions` 处理。

```sh
sudo install -m 644 deploy/tradingx-video-summary.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tradingx-video-summary.service
.qq-venv/bin/python -m tradingx_monitor.video_summary status
```

首次启用以当前事件建立基线。补发已下载的某一期可用 `.qq-venv/bin/python -m tradingx_monitor.video_summary enqueue --video-id 网站视频ID`。队列按文件哈希去重，保留转录和 Telegram 的两条回执。发送结果不确定时先在私聊核对，再用 `.qq-venv/bin/python -m tradingx_monitor.video_summary retry --video-id 网站视频ID`。

摘要标注作者提及的标的、关键价位、条件和播放时间。画面独有的标注可从笔记里的原视频链接回看。
