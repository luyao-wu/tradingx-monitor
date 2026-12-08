# 华尔街视频 GPT 深度摘要

新视频通过下载校验后进入摘要队列。FFmpeg 抽取音轨，本机 Whisper 生成完整带时间戳的逐字转录，Sub2API 的 GPT 模型整理深度投研纪要并挑选关键画面时间点。

Telegram 按顺序推送四类内容：
1. **详细摘要正文**：包含整体市场倾向、核心总览、全部标的/主题深度拆解（逻辑、关键价位、触发/失效条件、风险提示）及后续观察清单；超长时自动按段落拆分为多条消息，不截断后半段标的。
2. **关键画面截图**：按 GPT 选定的关键图表/点位时刻，通过 FFmpeg 截取高清帧并附时间戳与说明，以图片形式直接展示。
3. **完整深度笔记（`.md`）**：包含全部拆解、原话依据引文、关键截图索引以及完整带时间戳文字转录。
4. **全部文字转录（`.txt`）**：纯文本完整逐字稿，便于在手机端直接预览和全文检索。

## 服务器配置

安装可运行的 CPU 版 `whisper-cli` 和支持中文的多语言模型。Whisper 的动态库可以放在可执行文件旁边。摘要服务需要视频下载器处于运行中。

通过 `./monitor telegram configure` 配置接收私聊。如果只发摘要，在 `telegram_bot.json` 里设定 `enabled: true`、`events: []`、`send_video_files: false`。配置与已有 Telegram 目标对应。

在权限为 `0600` 的 `secrets/video_summary.json` 中配置 `model`、`api_key`、`whisper` 和 `whisper_model`。模型名以 `gpt-` 开头，API Key 来自 Sub2API 的 GPT 分组，两项 Whisper 路径为绝对路径。摘要通过本机 `127.0.0.1:18080` 的 `/v1/chat/completions` 处理。

可选的 faster-whisper 在服务器上使用双线程 CPU INT8 转录。音频以 90 秒为一段处理，段落边界保留重叠音频，输出时间戳对应原视频。在独立 Python 虚拟环境里用 `pip install --only-binary=:all: -r requirements-video-asr.txt` 安装，并下载 [Systran 多语言 base 模型](https://huggingface.co/Systran/faster-whisper-base/tree/ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66) 到本地目录。将虚拟环境的 Python 和模型目录的绝对路径分别写入同一配置中的 `faster_whisper_python` 和 `faster_whisper_model`。转录只加载本地文件。启用后仍需保留原 Whisper 程序和模型，快速转录失败时会自动回退。

```sh
sudo install -m 644 deploy/tradingx-video-summary.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tradingx-video-summary.service
.qq-venv/bin/python -m tradingx_monitor.video_summary status
```

首次启用以当前事件建立基线。补发已下载的某一期可用 `.qq-venv/bin/python -m tradingx_monitor.video_summary enqueue --video-id 网站视频ID`；如需对已发送过的视频用新版模板重跑（自动复用已存转录），可追加 `--force`。队列按文件哈希去重，并逐条持久化每段文本、每张截图和两份附件的 Telegram 送达回执。发送结果不确定时先在私聊核对，再用 `.qq-venv/bin/python -m tradingx_monitor.video_summary retry --video-id 网站视频ID`。

摘要标注作者提及的标的、关键价位、条件、风险和播放时间，配合关键画面截图与完整逐字稿方便快速复核。
