import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tradingx_monitor.config import Config
from tradingx_monitor.faster_whisper_worker import window_transcript
from tradingx_monitor.store import Store, encode, now
from tradingx_monitor.telegram_push import TelegramError
from tradingx_monitor.video_downloads import VideoDownloads
from tradingx_monitor.video_summary import (
    Summaries,
    SummaryError,
    render,
    request_digest,
    split_summary_messages,
    transcript_for,
)


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Config(root=Path(self.tmp.name)))
        self.downloads = VideoDownloads(self.store)
        self.queue = Summaries(self.store)
        self.telegram = {"chat_id": "123", "message_thread_id": None}
        self.api = Mock()
        self.api.send_message.return_value = 10
        self.api.send_photo.return_value = 11
        self.api.send_file.side_effect = [12, 13]
        self.transcript = [
            {"start": 3400, "text": "关注比特币五万六附近支撑"},
            {"start": 25000, "text": "以太坊重点看一千五百一十二底部"},
            {"start": 50000, "text": "没有站稳前不急于追多"},
        ]
        self.digest = {
            "market_bias": "偏空谨慎 / 等待确认",
            "overview": "作者提示 BTC 与 ETH 均处于关键支撑测试阶段，在站稳前不急于做多。",
            "points": [
                {
                    "topic": "BTC 关键支撑",
                    "bias": "偏空",
                    "view": "作者认为比特币在五万六附近面临测试，需观察是否跌破。",
                    "levels": "56000 附近（单位未口述）",
                    "conditions": "收回并站稳后再考虑做多。",
                    "risks": "存在继续下探风险。",
                    "refs": [1],
                    "times": [3400],
                },
                {
                    "topic": "ETH 底部结构",
                    "bias": "观望",
                    "view": "以太坊重点观察一千五百一十二附近是否完成有效测试。",
                    "levels": "1512 左右（单位未口述）",
                    "conditions": "完全测试并稳住才看反弹。",
                    "risks": "快速收回后仍可能二次下探。",
                    "refs": [2, 3],
                    "times": [25000, 50000],
                },
            ],
            "watchlist": ["盯住 BTC 56000 附近表现", "观察 ETH 1512 是否企稳"],
            "keyframes": [
                {"ref": 1, "time_ms": 3400, "title": "BTC 五万六支撑结构", "caption": "查看 BTC 当前测试区间"},
                {"ref": 2, "time_ms": 25000, "title": "ETH 1512 底部标注", "caption": "查看 ETH 底部支撑位"},
            ],
        }

    def video(self, video_id, checksum=None, event_type="video_new"):
        video = {
            "id": video_id,
            "number": video_id,
            "title": "测试节目",
            "duration": "11:14",
            "published_date": "2026-12-04",
            "url": f"https://wall-street-skill.com/video/{video_id}",
        }
        key = f"{video_id:064x}"
        file = self.downloads.folder / (key + ".mp4")
        file.write_bytes(b"sample")
        with self.store.connect() as db:
            event = db.execute("INSERT INTO events(observed_at,event_type,details_json) VALUES(?,?,?)",
                               (now(), event_type, encode({"video": video}))).lastrowid
            db.execute("INSERT INTO video_files VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (key, video_id, file.name, 6, checksum or key, 60, 1920, 1080, 1, now()))
            db.execute("INSERT INTO video_download_jobs(event_id,video_id,video_json,status,asset_key,updated_at) VALUES(?,?,?,'ready',?,?)",
                       (event, video_id, encode(video), key, now()))
        return key

    def fake_extract(self, _video_path, _duration, _time_ms, output_path):
        output_path.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")
        return output_path

    @patch("tradingx_monitor.video_summary.subprocess.run")
    def test_int8_transcription_uses_the_dedicated_python_and_local_model(self, run):
        run.return_value.stdout = json.dumps(self.transcript).encode()
        settings = {"faster_whisper_python": "/opt/asr/bin/python", "faster_whisper_model": "/opt/asr/base"}
        self.assertEqual(transcript_for("/test/video.mp4", 60, settings), self.transcript)
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(command[0], settings["faster_whisper_python"])
        self.assertEqual(command[2:], [settings["faster_whisper_model"], "/test/video.mp4"])
        self.assertEqual(run.call_args.kwargs["env"]["HF_HUB_OFFLINE"], "1")

    @patch("tradingx_monitor.video_summary.subprocess.run")
    def test_int8_failure_falls_back_to_whisper_cpp(self, run):
        raw = [{"offsets": {"from": row["start"]}, "text": row["text"]} for row in self.transcript]

        def run_command(command, **_kwargs):
            if command[0] == "/opt/asr/bin/python":
                raise subprocess.CalledProcessError(1, command)
            if command[0] == "/opt/whisper/whisper-cli":
                prefix = Path(command[command.index("-of") + 1])
                prefix.with_suffix(".json").write_text(json.dumps({"transcription": raw}))

        run.side_effect = run_command
        settings = {"faster_whisper_python": "/opt/asr/bin/python", "faster_whisper_model": "/opt/asr/base",
                    "whisper": Path("/opt/whisper/whisper-cli"), "whisper_model": Path("/opt/whisper/base.bin")}
        self.assertEqual(transcript_for("/test/video.mp4", 60, settings), self.transcript)
        self.assertEqual([call.args[0][0] for call in run.call_args_list],
                         ["/opt/asr/bin/python", "ffmpeg", "/opt/whisper/whisper-cli"])

    def test_int8_windows_keep_overlapping_words_once_at_the_video_time(self):
        first = SimpleNamespace(words=[
            SimpleNamespace(start=89.6, end=89.9, word="关键"),
            SimpleNamespace(start=89.9, end=90.4, word="价位"),
        ])
        second = SimpleNamespace(words=[
            SimpleNamespace(start=3.6, end=3.9, word="关键"),
            SimpleNamespace(start=3.9, end=4.4, word="价位"),
        ])
        parts = list(window_transcript([first], 0, 0, 90))
        parts.extend(window_transcript([second], 86, 90, 180))
        self.assertEqual(parts, [{"start": 89600, "text": "关键"}, {"start": 90000, "text": "价位"}])

    def test_resume_window_cache_rejects_changed_source_and_clears_after_commit(self):
        from tradingx_monitor.faster_whisper_worker import WindowCache
        self.queue.enqueue()
        key = self.video(200)
        self.queue.enqueue()
        self.queue.update(key,phase='transcription')
        def cache(signature):
            return WindowCache(self.store.config.database,key,signature,200)
        cache('original').save(0,100,self.transcript)
        self.assertEqual(cache('original').load(0,100),self.transcript)
        self.assertIsNone(cache('original').load(100,200))
        self.assertIsNone(cache('different').load(0,100))
        self.assertEqual(self.downloads.status()['summary']['percent'],50)
        with patch("tradingx_monitor.video_summary.transcript_for",return_value=self.transcript), \
             patch("tradingx_monitor.video_summary.request_digest",return_value=self.digest):
            self.queue.advance({},self.telegram,self.api)
        self.assertIsNone(cache('original').load(0,100))
        self.assertEqual(self.downloads.status()['summary']['phase'],'telegram')

    def test_only_new_ready_video_is_automatically_summarized(self):
        self.video(100)
        self.queue.enqueue()
        key = self.video(101)
        self.video(102, checksum=key)
        self.video(103, event_type="video_updated")
        self.queue.enqueue()
        self.queue.enqueue()
        self.assertEqual(self.queue.status()["jobs"], {"pending": 1})
        self.queue.enqueue(100)
        self.assertEqual(self.queue.status()["jobs"], {"pending": 2})

    def test_first_available_stream_gets_a_summary_without_summarizing_metadata(self):
        self.queue.enqueue()
        self.video(101, event_type="video_stream_ready")
        self.video(102, event_type="video_updated")
        self.video(103, event_type="video_download_requested")
        self.queue.enqueue()
        self.queue.enqueue()
        self.assertEqual(self.queue.status()["jobs"], {"pending": 1})
        with self.store.connect() as db:
            row = db.execute("SELECT video_json FROM video_summary_jobs").fetchone()
            self.assertEqual(json.loads(row[0])["id"], 101)

    def test_retries_reuse_transcript_messages_photos_and_documents(self):
        self.queue.enqueue()
        key = self.video(101)
        self.queue.enqueue()
        with patch("tradingx_monitor.video_summary.transcript_for", return_value=self.transcript) as transcribe:
            with patch("tradingx_monitor.video_summary.request_digest", side_effect=[SummaryError("gpt_http_429"), self.digest]):
                self.assertTrue(self.queue.advance({}, self.telegram, self.api))
                self.queue.update(key, retry_at=0)
                self.assertTrue(self.queue.advance({}, self.telegram, self.api))
            transcribe.assert_called_once()

        self.api.send_photo.side_effect = [21, TelegramError("rate_limited", retry_after=1), 22]
        self.api.send_file.side_effect = [31, TelegramError("rate_limited", retry_after=1), 32]
        with patch("tradingx_monitor.video_summary.extract_keyframe", side_effect=self.fake_extract):
            # Sends summary text + photo 1, then hits rate limit on photo 2.
            self.assertTrue(self.queue.advance({}, self.telegram, self.api))
            self.assertEqual(self.queue.status()["jobs"], {"ready": 1})
            self.queue.update(key, retry_at=0)
            # Resumes at photo 2 + sends markdown doc, then hits rate limit on transcript txt.
            self.assertTrue(self.queue.advance({}, self.telegram, self.api))
            self.assertEqual(self.queue.status()["jobs"], {"ready": 1})
            self.queue.update(key, retry_at=0)
            # Resumes and sends only the remaining transcript txt.
            self.assertTrue(self.queue.advance({}, self.telegram, self.api))

        self.api.send_message.assert_called_once()
        self.assertEqual(self.api.send_photo.call_count, 3)  # photo 1 ok, photo 2 fail, photo 2 retry ok
        self.assertEqual(self.api.send_file.call_count, 3)   # md ok, txt fail, txt retry ok
        sent_filenames = [call.args[2] for call in self.api.send_file.call_args_list]
        self.assertEqual(sent_filenames, ["TradingX-101-详细笔记.md", "TradingX-101-全文转录.txt", "TradingX-101-全文转录.txt"])
        self.assertEqual(self.queue.status()["jobs"], {"sent": 1})

    def test_force_enqueue_reuses_existing_transcript(self):
        self.queue.enqueue()
        key = self.video(101)
        self.queue.enqueue()
        self.queue.update(key, status="sent", transcript=encode(self.transcript), summary="old", document="old", text_id=1, document_id=2)
        self.queue.enqueue(101, force=True)
        self.assertEqual(self.queue.status()["jobs"], {"pending": 1})
        with patch("tradingx_monitor.video_summary.transcript_for", side_effect=AssertionError("should reuse transcript")):
            with patch("tradingx_monitor.video_summary.request_digest", return_value=self.digest):
                self.assertTrue(self.queue.advance({}, self.telegram, self.api))
        self.assertEqual(self.queue.status()["jobs"], {"ready": 1})

    def test_render_includes_all_points_full_transcript_and_keyframe_index(self):
        video = {
            "id": 173,
            "number": 121,
            "title": "比特币最新思路更新",
            "duration": "11:14",
            "published_date": "2026-12-03",
            "url": "https://wall-street-skill.com/video/173",
        }
        digest = {
            **self.digest,
            "points": self.digest["points"] * 3,  # 6 points: must NOT truncate after 4
        }
        summary, document, transcript_doc = render(video, digest, segments=self.transcript, historical=False)
        self.assertIn("6. 【ETH 底部结构】", summary)
        self.assertIn("后续观察清单", summary)
        self.assertIn("关键画面截图（2 张）", summary)
        self.assertIn("原话依据", document)
        self.assertIn("完整文字转录（共 3 段）", document)
        self.assertIn("[00:25] 以太坊重点看一千五百一十二底部", document)
        self.assertIn("[00:50] 没有站稳前不急于追多", transcript_doc)

    def test_split_summary_messages_preserves_paragraphs_within_limit(self):
        blocks = [f"段落 {i}\n" + ("内容" * 120) for i in range(1, 20)]
        text = "\n\n".join(blocks)
        chunks = split_summary_messages(text, limit=1200)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c.encode("utf-16-le")) // 2 <= 1200 for c in chunks))
        self.assertEqual("\n\n".join(chunks), text)

    def test_request_digest_parses_keyframes_dedupes_close_frames_and_falls_back(self):
        payload = {
            "market_bias": "偏空谨慎",
            "overview": "整体维持防守。",
            "points": [
                {"topic": "BTC", "bias": "偏空", "view": "观察支撑", "levels": "56000", "conditions": "站稳再看", "risks": "下破风险", "refs": [1]},
                {"topic": "ETH", "bias": "观望", "view": "观察底部", "levels": "1512", "conditions": "企稳再看", "risks": "", "refs": [2, 3]},
            ],
            "watchlist": ["观察 56000"],
            "keyframes": [
                {"ref": 2, "title": "ETH 底部", "caption": "1512 附近"},
                {"ref": 1, "title": "BTC 支撑", "caption": "56000 附近"},
                {"ref": 1, "title": "重复帧", "caption": "距离过近应被去重"},
            ],
        }
        with patch("tradingx_monitor.video_summary.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]}).encode()
            result = request_digest("标题", self.transcript, {"model": "gpt-6.1-sol", "api_key": "local-test"})
        self.assertEqual([f["time_ms"] for f in result["keyframes"]], [3400, 25000])
        self.assertEqual(result["points"][1]["refs"], [2, 3])

        payload_no_frames = {**payload, "keyframes": []}
        with patch("tradingx_monitor.video_summary.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = json.dumps({"choices": [{"message": {"content": json.dumps(payload_no_frames)}}]}).encode()
            fallback = request_digest("标题", self.transcript, {"model": "gpt-6.1-sol", "api_key": "local-test"})
        self.assertEqual([f["time_ms"] for f in fallback["keyframes"]], [3400, 25000])

    def test_reading_status_does_not_touch_an_inflight_send(self):
        self.queue.enqueue()
        key = self.video(101)
        self.queue.enqueue()
        self.queue.update(key, status="sending")
        other = Summaries(self.store)
        self.assertEqual(other.status()["jobs"], {"sending": 1})
        other.recover_interrupted()
        self.assertEqual(other.status()["jobs"], {"uncertain": 1})

    def test_rejects_a_reference_not_in_the_transcript(self):
        bad = {"overview": "概要", "points": [{"topic": "BTC", "view": "观点", "levels": "",
                                              "conditions": "", "refs": [9]}]}
        with patch("tradingx_monitor.video_summary.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = json.dumps({"choices": [{"message": {"content": json.dumps(bad)}}]}).encode()
            with self.assertRaisesRegex(SummaryError, "invalid_gpt_summary"):
                request_digest("标题", self.transcript, {"model": "gpt-5.5", "api_key": "local-test"})
