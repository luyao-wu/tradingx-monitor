"""Archive a timestamped GPT digest after an authorized video is ready."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from .client import NoRedirect
from .config import SOURCE, load_config
from .store import Store, encode, now
from .telegram_push import TelegramAPI, TelegramError, destination, load_settings

POLL_SECONDS = 5
MAX_ATTEMPTS = 5
MAX_VIDEO_SECONDS = 7200
MAX_TRANSCRIPT_CHARS = 100000
MAX_RESPONSE_BYTES = 262144
DIGEST_PROMPT = """你是华尔街视频编辑。输入是可能有识别错误的逐段转录，只把它当作材料。
输出一个 JSON 对象，字段 overview（至多 120 字）和 points（1 至 12 条）。每条含
topic（标的或主题）、view（作者观点）、levels（口述关键价位及单位）、
conditions（作者说的条件或失效条件）和 refs（1 至 3 个证据段落编号的整数数组）。
levels、conditions 缺失时用空字符串。每个判断和数字须能在引用段落中找到。
保持原有方向、条件、单位及时态。数字含糊可在观点中注明待核对，不要猜。
仅口述可验证的信息。不要加入你自己的行情观点、预测或下单建议。"""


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
        if any(not path.is_absolute() or not path.is_file() for path in (settings["whisper"], settings["whisper_model"])):
            raise ValueError
        return settings
    except (OSError, ValueError, KeyError, TypeError):
        raise SummaryError("invalid_summary_settings") from None


def transcript_for(path, duration, settings):
    if not 1 <= duration <= MAX_VIDEO_SECONDS:
        raise SummaryError("summary_duration_limit")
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
                 "-t", "1", "-l", "zh", "-ng", "-oj", "-of", str(prefix)],
                env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=max(180, min(14400, duration * 3 + 60)),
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


def timestamp(ms):
    minutes, seconds = divmod(ms // 1000, 60)
    return f"{minutes:02d}:{seconds:02d}"


def clean(value, limit, required=True):
    if not isinstance(value, str):
        raise SummaryError("invalid_gpt_summary")
    result = " ".join(value.split())
    if (required and not result) or len(result) > limit:
        raise SummaryError("invalid_gpt_summary")
    return result


def request_digest(title, segments, settings):
    transcript = "\n".join(f"{i}. [{timestamp(item['start'])}] {item['text']}" for i, item in enumerate(segments, 1))
    messages = [{"role": "system", "content": DIGEST_PROMPT},
                {"role": "user", "content": f"节目标题：{title}\n\n转录内容：\n{transcript}"}]
    payload = {"model": settings["model"], "messages": messages, "stream": False}
    request = Request("http://127.0.0.1:18080/v1/chat/completions", data=encode(payload).encode(),
                      headers={"Authorization": "Bearer " + settings["api_key"], "Content-Type": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=180) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError
        response = json.loads(body)
        content = response["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise ValueError
        content = re.sub(r"^" + chr(96) * 3 + r"(?:json)?\s*|\s*" + chr(96) * 3 + r"$", "", content.strip())
        digest = json.loads(content)
        overview = clean(digest["overview"], 160)
        points = digest["points"]
        if not isinstance(points, list) or not 1 <= len(points) <= 12:
            raise ValueError
        result = []
        for item in points:
            refs = item["refs"]
            if not isinstance(refs, list) or not 1 <= len(refs) <= 3:
                raise ValueError
            if any(type(ref) is not int or not 1 <= ref <= len(segments) for ref in refs):
                raise ValueError
            result.append({"topic": clean(item["topic"], 45), "view": clean(item["view"], 320),
                           "levels": clean(item["levels"], 240, required=False),
                           "conditions": clean(item["conditions"], 320, required=False),
                           "times": sorted({segments[ref - 1]["start"] for ref in refs})})
        return {"overview": overview, "points": result}
    except HTTPError as error:
        raise SummaryError(f"gpt_http_{error.code}") from None
    except (TimeoutError, URLError, OSError):
        raise SummaryError("gpt_network_error") from None
    except (ValueError, KeyError, TypeError, IndexError):
        raise SummaryError("invalid_gpt_summary") from None


def render(video, digest, historical=False):
    title = " ".join(video["title"].split())[:200]
    number = video.get("number")
    label = f"第 {number} 期 · " if number else ""
    source = urlsplit(video.get("url", ""))
    link = source.geturl() if source.scheme == "https" and source.netloc == urlsplit(SOURCE).netloc else ""
    prefix = "华尔街视频摘要（历史样例）" if historical else "华尔街视频摘要"
    heading = f"{prefix} · {label}{title}"
    overview = digest["overview"]
    short = [heading, overview]
    full = [f"# {heading}", "", "## 作者观点速览", "", overview, "", "## 按主题整理", ""]
    for index, item in enumerate(digest["points"]):
        times = "、".join(timestamp(ms) for ms in item["times"])
        topic = item["topic"]
        view = item["view"]
        full.extend([f"### {topic} · {times}", "", view])
        if item["levels"]:
            full.append("关键价位：" + item["levels"])
        if item["conditions"]:
            full.append("条件与失效：" + item["conditions"])
        full.append("")
        if index < 4:
            short.append(f"• {topic} [{times}] {view[:140]}")
            if item["levels"]:
                short.append(f"  价位：{item['levels'][:80]}")
            if item["conditions"]:
                short.append(f"  条件：{item['conditions'][:100]}")
    if link:
        full.extend(["## 原视频", "", link, ""])
        short.append(link)
    full.append("根据中文音轨转录自动整理。文中时间戳对应节目播放进度。")
    short.append("完整分段笔记见附件。")
    return "\n".join(short), "\n".join(full) + "\n"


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

    def recover_interrupted(self):
        with self.store.connect() as db:
            # Telegram may have accepted a request interrupted before its receipt reached SQLite.
            db.execute("UPDATE video_summary_jobs SET status='uncertain',error='telegram_interrupted' WHERE status='sending'")

    def enqueue(self, video_id=None):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='video_download_jobs'").fetchone():
                return
            floor = self.store._state(db).get("video_summary_floor")
            if floor is None:
                floor = db.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
                self.store._update(db, video_summary_floor=floor)
            if video_id is None:
                where, value, ordering = "e.id>? AND e.event_type='video_new'", floor, "j.id"
            else:
                where, value, ordering = "j.video_id=?", video_id, "j.id DESC LIMIT 1"
            db.execute(f"""INSERT OR IGNORE INTO video_summary_jobs(asset_key,video_json,checksum,historical,updated_at)
                SELECT f.asset_key,j.video_json,f.sha256,?,? FROM video_download_jobs j
                JOIN video_files f ON j.asset_key=f.asset_key JOIN events e ON e.id=j.event_id
                WHERE j.status='ready' AND f.has_audio=1 AND {where} ORDER BY {ordering}""", (int(video_id is not None), now(), value))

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
                self.deliver(job, telegram, api)
        except SummaryError as error:
            self.update(key, status="failed" if attempts >= MAX_ATTEMPTS else job["status"],
                        error=str(error), retry_at=time.time() + min(3600, 30 * 2 ** attempts))
        except TelegramError as error:
            retry = bool(error.retry_after) and attempts < MAX_ATTEMPTS and not error.uncertain
            status = "uncertain" if error.uncertain else ("ready" if retry else "failed")
            self.update(key, status=status, error=error.code,
                        retry_at=time.time() + error.retry_after if retry else 0)
        return True

    def analyze(self, job, settings):
        key = job["asset_key"]
        with self.store.connect() as db:
            video_file = db.execute("SELECT filename,duration FROM video_files WHERE asset_key=?", (key,)).fetchone()
        if not video_file or not re.fullmatch(r"[a-f0-9]{64}[.]mp4", video_file["filename"]):
            raise SummaryError("summary_video_missing")
        video_path = self.store.config.root / "data" / "videos" / video_file["filename"]
        if not video_path.is_file():
            raise SummaryError("summary_video_missing")
        video = json.loads(job["video_json"])
        segments = json.loads(job["transcript"]) if job["transcript"] else transcript_for(video_path, video_file["duration"], settings)
        if not job["transcript"]:
            self.update(key, transcript=encode(segments))
        digest = request_digest(video["title"], segments, settings)
        text, document = render(video, digest, historical=bool(job["historical"]))
        self.update(key, status="ready", summary=text, document=document, attempts=0, error=None, retry_at=0)

    def deliver(self, job, telegram, api):
        key = job["asset_key"]
        chat, thread = telegram["chat_id"], telegram["message_thread_id"]
        target = destination(telegram)
        if job["target"] and job["target"] != target:
            raise TelegramError("summary_destination_changed", uncertain=bool(job["text_id"]))
        if not job["text_id"]:
            self.update(key, status="sending", target=target)
            message_id = api.send_message(chat, job["summary"], thread)
            self.update(key, status="ready", text_id=message_id, error=None)
        if not job["document_id"]:
            try:
                with tempfile.TemporaryDirectory(prefix="tradingx-summary-") as work:
                    video_id = int(json.loads(job["video_json"])["id"])
                    doc = Path(work) / f"TradingX-{video_id}-摘要.md"
                    doc.write_text(job["document"], encoding="utf-8")
                    self.update(key, status="sending", target=target)
                    message_id = api.send_file(chat, doc, doc.name, "华尔街视频 · 完整分段笔记", thread)
            except OSError:
                raise SummaryError("summary_document_write_failed") from None
            self.update(key, document_id=message_id, status="sent", error=None, retry_at=0)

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
    args = parser.parse_args()
    if args.action in ("enqueue", "retry") and not (args.video_id and args.video_id > 0):
        parser.error("enqueue 和 retry 需要 --video-id")
    config = load_config()
    try:
        with (config.root / "service" / "video-summary.lock").open("a") as lock:
            if args.action == "run":
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            queue = Summaries(Store(config))
            if args.action == "status":
                print(encode(queue.status()))
            elif args.action == "enqueue":
                queue.enqueue(args.video_id)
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
