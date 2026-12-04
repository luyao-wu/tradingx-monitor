import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tradingx_monitor.config import Config
from tradingx_monitor.store import Store, encode, now
from tradingx_monitor.telegram_push import TelegramError
from tradingx_monitor.video_downloads import VideoDownloads
from tradingx_monitor.video_summary import Summaries, SummaryError, request_digest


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
        self.api.send_file.return_value = 11
        self.transcript = [{"start": 3400, "text": "关注比特币五万六"}]
        self.digest = {"overview": "观察支撑", "points": [
            {"topic": "BTC", "view": "观察支撑", "levels": "五万六", "conditions": "", "times": [3400]},
        ]}

    def video(self, video_id, checksum=None, event_type="video_new"):
        video = {"id": video_id, "number": video_id, "title": "测试节目", "url": f"https://wall-street-skill.com/video/{video_id}"}
        key = f"{video_id:064x}"
        file = self.downloads.folder / (key + ".mp4")
        file.write_bytes(b"sample")
        with self.store.connect() as db:
            event = db.execute("INSERT INTO events(observed_at,event_type,details_json) VALUES(?,?,?)",
                               (now(), event_type, encode({"video": video}))).lastrowid
            db.execute("INSERT INTO video_files VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (key, video_id, file.name, 6, checksum or key, 30, 640, 480, 1, now()))
            db.execute("INSERT INTO video_download_jobs(event_id,video_id,video_json,status,asset_key,updated_at) VALUES(?,?,?,'ready',?,?)",
                       (event, video_id, encode(video), key, now()))
        return key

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

    def test_retries_reuse_transcript_and_successful_message(self):
        self.queue.enqueue()
        key = self.video(101)
        self.queue.enqueue()
        with patch("tradingx_monitor.video_summary.transcript_for", return_value=self.transcript) as transcribe:
            with patch("tradingx_monitor.video_summary.request_digest", side_effect=[SummaryError("gpt_http_429"), self.digest]):
                self.assertTrue(self.queue.advance({}, self.telegram, self.api))
                self.queue.update(key, retry_at=0)
                self.assertTrue(self.queue.advance({}, self.telegram, self.api))
            transcribe.assert_called_once()
        self.api.send_file.side_effect = [TelegramError("rate_limited", retry_after=1), 11]
        self.assertTrue(self.queue.advance({}, self.telegram, self.api))
        self.assertEqual(self.queue.status()["jobs"], {"ready": 1})
        self.queue.update(key, retry_at=0)
        self.queue.advance({}, self.telegram, self.api)
        self.api.send_message.assert_called_once()
        self.assertEqual(self.queue.status()["jobs"], {"sent": 1})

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
