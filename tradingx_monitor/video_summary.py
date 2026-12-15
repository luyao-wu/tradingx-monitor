"""Archive a detailed timestamped GPT digest, keyframes and transcript after an authorized video is ready."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from .client import NoRedirect
from .config import SOURCE, load_config
from .store import Store, encode, now
from .telegram_push import TelegramAPI, TelegramError, destination, load_settings, split_text

POLL_SECONDS = 5
MAX_ATTEMPTS = 5
MAX_VIDEO_SECONDS = 7200
MAX_TRANSCRIPT_CHARS = 100000
MAX_RESPONSE_BYTES = 524288
MAX_SUMMARY_CHUNK = 3800
MAX_KEYFRAMES = 6
MIN_KEYFRAME_GAP_MS = 15000
KEYFRAME_SEEK_OFFSET_MS = 1500

DIGEST_PROMPT = """你是资深华尔街金融与加密视频编辑。输入是可能有同音识别错误的逐段中文语音转录，只把它当作原始材料。
请输出一个严格合法的 JSON 对象，包含以下字段：
- market_bias：字符串（至多 40 字），概括本期作者整体市场倾向/基调（如「偏空谨慎 / 等待关键位确认」「多空分化 / 逢低观察」）。
- overview：字符串（150 至 450 字），核心结论深度速览，概括本期背景、作者对主要标的的核心判断、主线逻辑及最关键的结论。
- points：对象数组（1 至 16 条），覆盖节目中提到的所有标的、宏观主题与交易思路，不要遗漏后半段内容。每条包含：
  - topic：标的或主题名称（至多 60 字）。
  - bias：该标的当前倾向（至多 30 字，如「偏空」「观望」「偏多」「风险提示」，无则空字符串）。
  - view：详细观点与推导逻辑（至多 600 字），充分还原作者的分析过程、类比依据和细节，不要过度压缩。
  - levels：作者口述的全部关键价位、区间、周期或时间节点及单位（至多 360 字，无则空字符串；未口述单位请注明）。
  - conditions：成立条件、进场/做多/追空触发信号、失效条件与操作节奏（至多 450 字，无则空字符串）。
  - risks：作者提及的风险提示、反例或不确定因素（至多 300 字，无则空字符串）。
  - refs：1 至 6 个证据段落编号的整数数组。
- watchlist：字符串数组（0 至 8 条，每条至多 220 字），提炼后续重点观察与执行清单（明确写清盯什么位置、什么条件成立再行动）。
- keyframes：对象数组（2 至 6 条），挑选节目中最值得截取视频画面的关键时刻（优先选择作者讲 K 线图、关键支撑阻力位、历史走势类比或交易结构时，覆盖不同标的且时间分散，避开纯开场寒暄和结尾告别）。每条包含：
  - ref：对应转录段落编号（整数）。
  - title：截图简短标题（至多 45 字）。
  - caption：截图说明（至多 180 字），说明该画面重点看什么价位或结构。

严格遵守：
1. 每个判断和数字须能在对应引用段落中找到，不得编造原话未提及的价格、指标或结论。
2. 对明显的语音识别同音错字（如「彼特地」实为比特币）可按金融语境顺畅还原，但数字含糊处须注明「待核对」，不要猜测。
3. 保持原有方向、条件、单位及时态。仅整理作者口述观点，不要加入你自己的行情预测或下单建议。"""


class SummaryError(Exception):
    pass


def settings_for(config):
    path = config.root / "secrets" / "video_summary.json"
    try:
        if path.stat().st_mode & 0o077:
            raise SummaryError("summary_settings_permissions")
        settings = json.loads(path.read_text())
        if not isinstance(settings, dict):
            raise ValueError
        model = settings["model"]
        api_key = settings["api_key"]
        if not isinstance(model, str) or not re.fullmatch(r"gpt-[A-Za-z0-9_.-]{1,80}", model):
            raise ValueError
        if not isinstance(api_key, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{16,250}", api_key):
            raise ValueError
        settings["whisper"] = Path(settings["whisper"])
        settings["whisper_model"] = Path(settings["whisper_model"])
        if any(not item.is_absolute() or not item.is_file() for item in (settings["whisper"], settings["whisper_model"])):
            raise ValueError
        if "faster_whisper_python" in settings or "faster_whisper_model" in settings:
            python = Path(settings["faster_whisper_python"])
            model_dir = Path(settings["faster_whisper_model"])
            if not (python.is_absolute() and model_dir.is_absolute()):
                raise ValueError
            settings.update(faster_whisper_python=python, faster_whisper_model=model_dir)
        return settings
    except (OSError, ValueError, KeyError, TypeError):
        raise SummaryError("invalid_summary_settings") from None


def transcript_for(path, duration, settings, *, checkpoint=()):
    if not 1 <= duration <= MAX_VIDEO_SECONDS:
        raise SummaryError("summary_duration_limit")
    timeout = max(180, min(14400, duration * 3 + 60))
    if settings.get("faster_whisper_python"):
        started = time.monotonic()
        try:
            result = subprocess.run(
                [str(settings["faster_whisper_python"]), str(Path(__file__).with_name("faster_whisper_worker.py")),
                 str(settings["faster_whisper_model"]), str(path), *map(str,checkpoint)],
                env={**os.environ, "HF_HUB_OFFLINE": "1", "PYTHONNOUSERSITE": "1"},
                check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
            )
            segments = json.loads(result.stdout)
            if not segments or sum(len(item["text"]) for item in segments) > MAX_TRANSCRIPT_CHARS:
                raise ValueError
            last_start = 0
            for item in segments:
                start = item["start"]
                if type(start) is not int or not last_start <= start <= (duration + 1) * 1000:
                    raise ValueError
                if not isinstance(item["text"], str) or not item["text"].strip():
                    raise ValueError
                last_start = start
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            if isinstance(error,subprocess.CalledProcessError) and error.returncode == -signal.SIGTERM:
                raise SummaryError("transcription_interrupted") from None
            print(f"faster_whisper_fallback error={type(error).__name__}", file=sys.stderr, flush=True)
        else:
            print(f"transcript_ready engine=faster_whisper seconds={time.monotonic() - started:.1f}", flush=True)
            return segments
    whisper = settings["whisper"]
    env = {**os.environ, "LD_LIBRARY_PATH": str(whisper.parent), "OMP_NUM_THREADS": "1"}
    try:
        with tempfile.TemporaryDirectory(prefix="tradingx-transcript-") as tmp:
            wav = Path(tmp) / "speech.wav"
            prefix = Path(tmp) / "transcript"
            subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-i", str(path), "-map", "0:a:0",
                 "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180,
            )
            subprocess.run(
                [str(whisper), "-m", str(settings["whisper_model"]), "-f", str(wav),
                 "-t", "2", "-l", "zh", "-ng", "-oj", "-of", str(prefix)],
                env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=timeout,
            )
            raw = json.loads(prefix.with_suffix(".json").read_text())["transcription"]
            segments = [
                {"start": item["offsets"]["from"], "text": item["text"].strip()}
                for item in raw if item["text"].strip()
            ]
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise SummaryError("local_transcription_failed") from None
    if not segments or sum(len(item["text"]) for item in segments) > MAX_TRANSCRIPT_CHARS:
        raise SummaryError("transcript_empty_or_oversized")
    return segments


def extract_keyframe(video_path, duration, time_ms, output_path):
    duration = max(0.0, float(duration or 0))
    primary = max(0.0, (time_ms + KEYFRAME_SEEK_OFFSET_MS) / 1000.0)
    if duration > 1.0:
        primary = min(duration - 1.0, primary)
    candidates = [primary]
    fallback = max(0.0, min(max(0.0, duration - 0.5), time_ms / 1000.0)) if duration > 0.5 else max(0.0, time_ms / 1000.0)
    if abs(fallback - primary) > 0.2:
        candidates.append(fallback)
    for seek in candidates:
        output_path.unlink(missing_ok=True)
        try:
            subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-ss", f"{seek:.3f}",
                 "-i", str(video_path), "-frames:v", "1", "-vf", "scale='min(1920,iw)':-2",
                 "-q:v", "3", str(output_path)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if output_path.is_file() and output_path.stat().st_size > 0:
            return output_path
    raise SummaryError("keyframe_extract_failed")


def timestamp(ms):
    minutes, seconds = divmod(max(0, int(ms)) // 1000, 60)
    return f"{minutes:02d}:{seconds:02d}"


def clean(value, limit, required=True):
    if not isinstance(value, str):
        raise SummaryError("invalid_gpt_summary")
    result = " ".join(value.split())
    if (required and not result) or len(result) > limit:
        raise SummaryError("invalid_gpt_summary")
    return result


def dedupe_keyframes(frames):
    ordered = sorted(frames, key=lambda item: item["time_ms"])
    selected = []
    for item in ordered:
        if selected and item["time_ms"] - selected[-1]["time_ms"] < MIN_KEYFRAME_GAP_MS:
            continue
        selected.append(item)
        if len(selected) >= MAX_KEYFRAMES:
            break
    return selected


def fallback_keyframes(points):
    candidates = []
    for item in points:
        times = item.get("times") or []
        if not times:
            continue
        detail = item["levels"] or item["conditions"] or item["view"]
        candidates.append({
            "time_ms": times[0],
            "title": item["topic"][:45],
            "caption": detail[:180],
        })
    return dedupe_keyframes(candidates)[:4]


def request_digest(title, segments, settings):
    transcript = "\n".join(f"{i}. [{timestamp(item['start'])}] {item['text']}" for i, item in enumerate(segments, 1))
    messages = [{"role": "system", "content": DIGEST_PROMPT},
                {"role": "user", "content": f"节目标题：{title}\n\n转录内容：\n{transcript}"}]
    payload = {"model": settings["model"], "messages": messages, "stream": False}
    request = Request("http://127.0.0.1:18080/v1/chat/completions", data=encode(payload).encode(),
                      headers={"Authorization": "Bearer " + settings["api_key"], "Content-Type": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=240) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError
        response = json.loads(body)
        content = response["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise ValueError
        content = re.sub(r"^" + chr(96) * 3 + r"(?:json)?\s*|\s*" + chr(96) * 3 + r"$", "", content.strip())
        digest = json.loads(content)
        market_bias = clean(digest.get("market_bias", ""), 60, required=False)
        overview = clean(digest["overview"], 600)
        points = digest["points"]
        if not isinstance(points, list) or not 1 <= len(points) <= 16:
            raise ValueError
        result = []
        for item in points:
            refs = item["refs"]
            if not isinstance(refs, list) or not 1 <= len(refs) <= 6:
                raise ValueError
            if any(type(ref) is not int or not 1 <= ref <= len(segments) for ref in refs):
                raise ValueError
            unique_refs = sorted(set(refs))
            result.append({
                "topic": clean(item["topic"], 80),
                "bias": clean(item.get("bias", ""), 40, required=False),
                "view": clean(item["view"], 700),
                "levels": clean(item.get("levels", ""), 420, required=False),
                "conditions": clean(item.get("conditions", ""), 520, required=False),
                "risks": clean(item.get("risks", ""), 360, required=False),
                "refs": unique_refs,
                "times": sorted({segments[ref - 1]["start"] for ref in unique_refs}),
            })
        raw_watchlist = digest.get("watchlist", [])
        if not isinstance(raw_watchlist, list) or len(raw_watchlist) > 8:
            raise ValueError
        watchlist = [clean(entry, 260) for entry in raw_watchlist]
        raw_keyframes = digest.get("keyframes", [])
        if not isinstance(raw_keyframes, list) or len(raw_keyframes) > 10:
            raise ValueError
        parsed_keyframes = []
        for frame in raw_keyframes:
            if not isinstance(frame, dict):
                raise ValueError
            ref = frame["ref"]
            if type(ref) is not int or not 1 <= ref <= len(segments):
                raise ValueError
            parsed_keyframes.append({
                "ref": ref,
                "time_ms": segments[ref - 1]["start"],
                "title": clean(frame["title"], 60),
                "caption": clean(frame.get("caption", ""), 220, required=False),
            })
        keyframes = dedupe_keyframes(parsed_keyframes) if parsed_keyframes else fallback_keyframes(result)
        return {
            "market_bias": market_bias,
            "overview": overview,
            "points": result,
            "watchlist": watchlist,
            "keyframes": keyframes,
        }
    except HTTPError as error:
        raise SummaryError(f"gpt_http_{error.code}") from None
    except (TimeoutError, URLError, OSError):
        raise SummaryError("gpt_network_error") from None
    except (ValueError, KeyError, TypeError, IndexError):
        raise SummaryError("invalid_gpt_summary") from None


def split_summary_messages(text, limit=MAX_SUMMARY_CHUNK):
    """Split a long summary on paragraph/line boundaries while respecting Telegram's UTF-16 limit."""
    def units(value):
        return len(value.encode("utf-16-le")) // 2

    if units(text) <= limit:
        return [text]
    blocks = text.split("\n\n")
    chunks, current = [], ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if units(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        if units(block) <= limit:
            current = block
            continue
        for line in block.split("\n"):
            candidate = f"{current}\n{line}" if current else line
            if units(candidate) <= limit:
                current = candidate
                continue
            if current:
                chunks.append(current)
                current = ""
            if units(line) <= limit:
                current = line
            else:
                parts = split_text(line, limit)
                chunks.extend(parts[:-1])
                current = parts[-1]
    if current:
        chunks.append(current)
    return chunks or [""]


def format_transcript_lines(segments):
    return [f"[{timestamp(item['start'])}] {item['text']}" for item in segments]


def render_transcript_doc(video, segments, historical=False):
    title = " ".join(video["title"].split())[:200]
    number = video.get("number")
    label = f"第 {number} 期 · " if number else ""
    prefix = "华尔街视频完整文字转录（历史样例）" if historical else "华尔街视频完整文字转录"
    source = urlsplit(video.get("url", ""))
    link = source.geturl() if source.scheme == "https" and source.netloc == urlsplit(SOURCE).netloc else ""
    lines = [f"{prefix} · {label}{title}"]
    meta = []
    if video.get("published_date"):
        meta.append(f"发布日期：{video['published_date']}")
    if video.get("duration"):
        meta.append(f"视频时长：{video['duration']}")
    meta.append(f"转录段落：{len(segments)} 段")
    lines.append(" ｜ ".join(meta))
    if link:
        lines.append(f"原视频：{link}")
    lines.extend(["说明：由本地 Whisper 根据中文音轨自动转录，可能存在少量同音错字，时间戳对应节目播放进度。", "", "=" * 48, ""])
    lines.extend(format_transcript_lines(segments))
    return "\n".join(lines) + "\n"


def render(video, digest, segments=None, historical=False):
    segments = segments or []
    title = " ".join(video["title"].split())[:200]
    number = video.get("number")
    label = f"第 {number} 期 · " if number else ""
    source = urlsplit(video.get("url", ""))
    link = source.geturl() if source.scheme == "https" and source.netloc == urlsplit(SOURCE).netloc else ""
    prefix = "华尔街视频深度摘要（历史样例）" if historical else "华尔街视频深度摘要"
    heading = f"{prefix} · {label}{title}"
    overview = digest["overview"]
    market_bias = digest.get("market_bias", "")
    watchlist = digest.get("watchlist", [])
    keyframes = digest.get("keyframes", [])

    meta_parts = []
    if video.get("published_date"):
        meta_parts.append(f"日期：{video['published_date']}")
    if video.get("duration"):
        meta_parts.append(f"时长：{video['duration']}")
    if market_bias:
        meta_parts.append(f"整体倾向：{market_bias}")
    meta_line = " ｜ ".join(meta_parts)

    short_blocks = []
    header_block = f"📺 {heading}" + (f"\n{meta_line}" if meta_line else "")
    short_blocks.append(header_block)
    short_blocks.append(f"📌 核心总览\n{overview}")

    full = [f"# {heading}", ""]
    if meta_parts:
        for entry in meta_parts:
            full.append(f"- {entry}")
        if link:
            full.append(f"- 原视频：{link}")
        full.append("")
    elif link:
        full.extend([f"- 原视频：{link}", ""])
    full.extend(["## 核心总览", "", overview, "", "## 分标的与主题深度拆解", ""])

    for index, item in enumerate(digest["points"], 1):
        times = "、".join(timestamp(ms) for ms in item["times"])
        topic = item["topic"]
        bias = item.get("bias", "")
        bias_tag = f"（{bias}）" if bias else ""
        view = item["view"]

        point_lines = []
        if index == 1:
            point_lines.append("📊 分标的 / 主题详析")
        point_lines.extend([f"{index}. 【{topic}】 [{times}]{bias_tag}", view])
        if item.get("levels"):
            point_lines.append(f"• 关键价位：{item['levels']}")
        if item.get("conditions"):
            point_lines.append(f"• 条件与失效：{item['conditions']}")
        if item.get("risks"):
            point_lines.append(f"• 风险提示：{item['risks']}")
        short_blocks.append("\n".join(point_lines))

        full.extend([f"### {index}. {topic} · {times}{bias_tag}", "", view, ""])
        if item.get("levels"):
            full.append(f"- **关键价位**：{item['levels']}")
        if item.get("conditions"):
            full.append(f"- **条件与失效**：{item['conditions']}")
        if item.get("risks"):
            full.append(f"- **风险提示**：{item['risks']}")
        refs = item.get("refs") or []
        quotes = [
            f"`[{timestamp(segments[ref - 1]['start'])}]` {segments[ref - 1]['text']}"
            for ref in refs if 1 <= ref <= len(segments)
        ]
        if quotes:
            full.append("- **原话依据**：")
            for quote in quotes:
                full.append(f"  - {quote}")
        full.append("")

    if watchlist:
        short_blocks.append("🎯 后续观察清单\n" + "\n".join(f"• {entry}" for entry in watchlist))
        full.extend(["## 后续观察与执行清单", ""])
        for entry in watchlist:
            full.append(f"- {entry}")
        full.append("")

    if keyframes:
        full.extend(["## 关键画面截图索引", ""])
        for idx, frame in enumerate(keyframes, 1):
            caption = f" — {frame['caption']}" if frame.get("caption") else ""
            full.append(f"{idx}. `[{timestamp(frame['time_ms'])}]` **{frame['title']}**{caption}")
        full.append("")

    if segments:
        full.extend([f"## 完整文字转录（共 {len(segments)} 段）", ""])
        for line in format_transcript_lines(segments):
            full.append(line)
        full.append("")

    footer_lines = []
    if link:
        footer_lines.append(f"🔗 原视频：{link}")
        full.extend(["## 原视频", "", link, ""])

    attachments = []
    if keyframes:
        attachments.append(f"关键画面截图（{len(keyframes)} 张）")
    attachments.append("完整深度笔记（.md）")
    if segments:
        attachments.append("全部文字转录（.txt）")
    footer_lines.append("📎 随后附上：" + "、".join(attachments) + "。")
    short_blocks.append("\n".join(footer_lines))
    full.append("根据中文音轨自动转录与 GPT 深度整理。文中时间戳对应节目播放进度。")

    transcript_doc = render_transcript_doc(video, segments, historical=historical) if segments else ""
    return "\n\n".join(short_blocks), "\n".join(full) + "\n", transcript_doc


class Summaries:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS video_summary_jobs (
                asset_key TEXT PRIMARY KEY, video_json TEXT NOT NULL, checksum TEXT NOT NULL UNIQUE,
                historical INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                retry_at REAL NOT NULL DEFAULT 0, error TEXT, transcript TEXT, summary TEXT, document TEXT,
                target TEXT, text_id INTEGER, document_id INTEGER, updated_at TEXT NOT NULL
            )""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(video_summary_jobs)").fetchall()}
            for name in ("digest_json", "transcript_doc", "keyframes_json", "delivery_state", "phase"):
                if name not in columns:
                    db.execute(f"ALTER TABLE video_summary_jobs ADD COLUMN {name} TEXT")

    def recover_interrupted(self):
        with self.store.connect() as db:
            # Telegram may have accepted a request interrupted before its receipt reached SQLite.
            db.execute("UPDATE video_summary_jobs SET status='uncertain',error='telegram_interrupted' WHERE status='sending'")

    def enqueue(self, video_id=None, force=False):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='video_download_jobs'").fetchone():
                return
            floor = self.store._state(db).get("video_summary_floor")
            if floor is None:
                floor = db.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
                self.store._update(db, video_summary_floor=floor)
            if video_id is None:
                where, value, ordering = "e.id>? AND e.event_type IN ('video_new','video_stream_ready')", floor, "j.id"
            else:
                where, value, ordering = "j.video_id=?", video_id, "j.id DESC LIMIT 1"
            db.execute(f"""INSERT OR IGNORE INTO video_summary_jobs(asset_key,video_json,checksum,historical,updated_at)
                SELECT f.asset_key,j.video_json,f.sha256,?,? FROM video_download_jobs j
                JOIN video_files f ON j.asset_key=f.asset_key JOIN events e ON e.id=j.event_id
                WHERE j.status='ready' AND f.has_audio=1 AND {where} ORDER BY {ordering}""", (int(video_id is not None), now(), value))
            if video_id is not None and force:
                db.execute("""UPDATE video_summary_jobs SET
                    historical=1, status='pending', attempts=0, retry_at=0, error=NULL,
                    summary=NULL, document=NULL, digest_json=NULL, transcript_doc=NULL,
                    keyframes_json=NULL, delivery_state=NULL, target=NULL, text_id=NULL, document_id=NULL,
                    updated_at=?
                    WHERE json_extract(video_json, '$.id')=?""", (now(), video_id))

    def update(self, asset_key, **fields):
        fields = {**fields, "updated_at": now()}
        assignments = ",".join(f"{name}=?" for name in fields)
        with self.store.connect() as db:
            db.execute(f"UPDATE video_summary_jobs SET {assignments} WHERE asset_key=?", (*fields.values(), asset_key))

    def advance(self, settings, telegram, api):
        with self.store.connect() as db:
            job = db.execute("""SELECT * FROM video_summary_jobs WHERE status IN ('pending','ready')
                 AND retry_at<=? ORDER BY CASE status WHEN 'ready' THEN 0 ELSE 1 END, rowid LIMIT 1""", (time.time(),)).fetchone()
        if not job:
            return False
        key, attempts = job["asset_key"], job["attempts"] + 1
        self.update(key, attempts=attempts)
        try:
            if job["status"] == "pending":
                self.analyze(job, settings)
            else:
                started = time.monotonic()
                self.update(key,phase="telegram")
                self.deliver(job, telegram, api)
                self.store.record_elapsed(json.loads(job["video_json"])["id"], "telegram", started)
        except SummaryError as error:
            self.update(key, status="failed" if attempts >= MAX_ATTEMPTS else job["status"],
                        error=str(error), retry_at=time.time() + min(3600, 30 * 2 ** attempts))
        except TelegramError as error:
            retry = bool(error.retry_after) and attempts < MAX_ATTEMPTS and not error.uncertain
            status = "uncertain" if error.uncertain else ("ready" if retry else "failed")
            self.update(key, status=status, error=error.code,
                        retry_at=time.time() + error.retry_after if retry else 0)
        return True

    def _video_file(self, key):
        with self.store.connect() as db:
            video_file = db.execute(
                "SELECT filename,duration,width,height FROM video_files WHERE asset_key=?", (key,)
            ).fetchone()
        if not video_file or not re.fullmatch(r"[a-f0-9]{64}[.]mp4", video_file["filename"]):
            raise SummaryError("summary_video_missing")
        video_path = self.store.config.root / "data" / "videos" / video_file["filename"]
        if not video_path.is_file():
            raise SummaryError("summary_video_missing")
        return video_file, video_path

    def analyze(self, job, settings):
        key = job["asset_key"]
        video_file, video_path = self._video_file(key)
        video = json.loads(job["video_json"])
        started = time.monotonic()
        if job["transcript"]:
            segments = json.loads(job["transcript"])
        else:
            self.update(key,phase="transcription")
            checkpoint = (self.store.config.database,key,job["checksum"])
            segments = transcript_for(video_path,video_file["duration"],settings,checkpoint=checkpoint)
            with self.store.connect() as db:
                db.execute("UPDATE video_summary_jobs SET transcript=?,updated_at=? WHERE asset_key=?",
                           (encode(segments),now(),key))
                db.execute("DELETE FROM asr_windows WHERE asset_key=?",(key,))
            self.store.record_elapsed(video["id"], "transcription", started)
        self.update(key,phase="digest")
        started = time.monotonic()
        digest = request_digest(video["title"], segments, settings)
        self.store.record_elapsed(video["id"], "digest", started)
        text, document, transcript_doc = render(video, digest, segments=segments, historical=bool(job["historical"]))
        keyframes = digest.get("keyframes", [])
        self.update(
            key,
            status="ready",
            phase="telegram",
            summary=text,
            document=document,
            digest_json=encode(digest),
            transcript_doc=transcript_doc,
            keyframes_json=encode(keyframes),
            attempts=0,
            error=None,
            retry_at=0,
        )

    def deliver(self, job, telegram, api):
        key = job["asset_key"]
        chat, thread = telegram["chat_id"], telegram["message_thread_id"]
        target = destination(telegram)
        state = json.loads(job["delivery_state"]) if job["delivery_state"] else {}
        text_ids = list(state.get("text_ids") or ([job["text_id"]] if job["text_id"] else []))
        photo_ids = dict(state.get("photo_ids") or {})
        document_id = state.get("document_id") or job["document_id"]
        transcript_id = state.get("transcript_id")
        sent_any = bool(text_ids or photo_ids or document_id or transcript_id)
        if job["target"] and job["target"] != target:
            raise TelegramError("summary_destination_changed", uncertain=sent_any)

        video = json.loads(job["video_json"])
        video_id = int(video["id"])
        number = video.get("number")
        episode = f"第 {number} 期" if number else f"#{video_id}"

        def persist(status="ready", **extra):
            payload = {
                "text_ids": text_ids,
                "photo_ids": photo_ids,
                "document_id": document_id,
                "transcript_id": transcript_id,
            }
            self.update(
                key,
                status=status,
                target=target,
                text_id=text_ids[0] if text_ids else None,
                document_id=document_id,
                delivery_state=encode(payload),
                error=None,
                **extra,
            )

        summary_chunks = split_summary_messages(job["summary"])
        for index in range(len(text_ids), len(summary_chunks)):
            self.update(key, status="sending", target=target)
            message_id = api.send_message(chat, summary_chunks[index], thread)
            text_ids.append(message_id)
            persist("ready")

        keyframes = json.loads(job["keyframes_json"]) if job["keyframes_json"] else []
        if keyframes and any(str(idx) not in photo_ids for idx in range(len(keyframes))):
            video_file, video_path = self._video_file(key)
            if (video_file["width"] or 0) > 0 and (video_file["height"] or 0) > 0:
                try:
                    with tempfile.TemporaryDirectory(prefix="tradingx-keyframes-") as work:
                        for idx, frame in enumerate(keyframes):
                            slot = str(idx)
                            if slot in photo_ids:
                                continue
                            stamp = timestamp(frame["time_ms"])
                            img_path = Path(work) / f"TradingX-{video_id}-{idx + 1}-{stamp.replace(':', '')}.jpg"
                            extract_keyframe(video_path, video_file["duration"], frame["time_ms"], img_path)
                            caption = f"📸 {episode} 关键截图 {idx + 1}/{len(keyframes)} · [{stamp}] {frame['title']}"
                            if frame.get("caption"):
                                caption += f"\n{frame['caption']}"
                            self.update(key, status="sending", target=target)
                            message_id = api.send_photo(chat, img_path, img_path.name, caption, thread)
                            photo_ids[slot] = message_id
                            persist("ready")
                except OSError:
                    raise SummaryError("summary_keyframe_write_failed") from None

        if not document_id:
            try:
                with tempfile.TemporaryDirectory(prefix="tradingx-summary-") as work:
                    doc = Path(work) / f"TradingX-{video_id}-详细笔记.md"
                    doc.write_text(job["document"], encoding="utf-8")
                    self.update(key, status="sending", target=target)
                    caption = f"📝 华尔街视频 · {episode}完整深度笔记（含全文转录）"
                    document_id = api.send_file(chat, doc, doc.name, caption, thread)
            except OSError:
                raise SummaryError("summary_document_write_failed") from None
            persist("ready" if job["transcript_doc"] and not transcript_id else "sent", retry_at=0)

        if job["transcript_doc"] and not transcript_id:
            try:
                with tempfile.TemporaryDirectory(prefix="tradingx-transcript-doc-") as work:
                    txt = Path(work) / f"TradingX-{video_id}-全文转录.txt"
                    txt.write_text(job["transcript_doc"], encoding="utf-8")
                    self.update(key, status="sending", target=target)
                    caption = f"📄 华尔街视频 · {episode}完整文字转录（可直接预览搜索）"
                    transcript_id = api.send_file(chat, txt, txt.name, caption, thread)
            except OSError:
                raise SummaryError("summary_document_write_failed") from None
            persist("sent", retry_at=0)
        elif document_id:
            persist("sent", retry_at=0)

    def retry(self, video_id):
        with self.store.connect() as db:
            count = db.execute("""UPDATE video_summary_jobs SET
                status=CASE WHEN summary IS NULL THEN 'pending' ELSE 'ready' END,
                retry_at=0, attempts=0, error=NULL, updated_at=?
                WHERE json_extract(video_json, '$.id')=? AND status IN ('failed','uncertain')""",
                (now(), video_id)).rowcount
        return {"retried": count}

    def status(self):
        with self.store.connect() as db:
            counts = dict(db.execute("SELECT status,count(*) FROM video_summary_jobs GROUP BY status"))
            last = db.execute("SELECT status,error,updated_at FROM video_summary_jobs ORDER BY updated_at DESC,rowid DESC LIMIT 1").fetchone()
        return {"jobs": counts, "latest": dict(last) if last else None}


def main():
    parser = argparse.ArgumentParser(description="华尔街视频 GPT 摘要队列")
    parser.add_argument("action", choices=("run", "status", "enqueue", "retry"))
    parser.add_argument("--video-id", type=int)
    parser.add_argument("--force", action="store_true", help="重新分析并补发已处理的指定视频（复用已存转录）")
    args = parser.parse_args()
    if args.action in ("enqueue", "retry") and not (args.video_id and args.video_id > 0):
        parser.error("enqueue 和 retry 需要 --video-id")
    if args.force and args.action != "enqueue":
        parser.error("--force 仅支持配合 enqueue --video-id 使用")
    config = load_config()
    try:
        with (config.root / "service" / "video-summary.lock").open("a") as lock:
            if args.action == "run":
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            queue = Summaries(Store(config))
            if args.action == "status":
                print(encode(queue.status()))
            elif args.action == "enqueue":
                queue.enqueue(args.video_id, force=args.force)
                print(encode(queue.status()))
            elif args.action == "retry":
                print(encode(queue.retry(args.video_id)))
            else:
                settings = settings_for(config)
                telegram = load_settings(config)
                if not telegram["enabled"]:
                    raise SummaryError("telegram_disabled")
                api = TelegramAPI(config)
                queue.recover_interrupted()
                stopped = False

                def stop(_signum, _frame):
                    nonlocal stopped
                    stopped = True

                signal.signal(signal.SIGTERM, stop)
                signal.signal(signal.SIGINT, stop)
                while not stopped:
                    queue.enqueue()
                    if not queue.advance(settings, telegram, api):
                        time.sleep(POLL_SECONDS)
    except (SummaryError, TelegramError, sqlite3.Error, OSError) as error:
        code = str(error) if isinstance(error, SummaryError) else type(error).__name__
        parser.exit(1, f"视频摘要服务：{code}\n")


if __name__ == "__main__":
    main()
