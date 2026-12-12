"""End-to-end event and queue checks with temporary databases and fake destinations."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tradingx_monitor.config import Config
from tradingx_monitor.qq_push import QQQueue, save_settings
from tradingx_monitor.store import Store, encode, now
from tradingx_monitor.telegram_push import TelegramQueue
from tradingx_monitor.video_downloads import VideoDownloads
from tradingx_monitor.videos import VideoClient, VideoMonitor
from test_monitor import post, snapshot
from test_videos import course


class PolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Config(root=Path(temp.name))
        self.store = Store(self.config)
        # Existing installations can still list video_updated.
        events = ["new_post", "updated", "video_new", "video_updated"]
        save_settings(self.config, dict(appid="123", target_group_number="456",
            target_group_name="test", group_openid="test_group", enabled=True,
            send_video_files=True, events=events))
        (self.config.root / "telegram_bot.json").write_text(encode(dict(
            enabled=True, chat_id="12345", send_video_files=True, events=events)))
        self.videos = VideoMonitor(self.store)
        self.workers()
        self.enqueue()

    def workers(self):
        self.qq = QQQueue(self.store)
        self.tg = TelegramQueue(self.store)
        self.downloads = VideoDownloads(self.store)

    def enqueue(self):
        self.downloads.enqueue()
        self.qq.enqueue()
        self.tg.enqueue()

    def catalog(self, *items):
        client = Mock()
        client._get.side_effect = [{"courses": list(items)}, {"episodes": []}]
        return self.videos.apply(VideoClient(self.config, client).fetch())

    def ingest(self, posts):
        return self.store.success(snapshot(posts), now())

    def messages(self):
        with self.store.connect() as db:
            qq = list(db.execute("SELECT message_type,content FROM qq_outbox WHERE status='pending' ORDER BY id"))
            tg = list(db.execute("SELECT message_type,content FROM telegram_outbox WHERE status='pending' ORDER BY id"))
        self.assertEqual([tuple(row) for row in qq], [tuple(row) for row in tg])
        return [row["content"] for row in qq]

    def test_six_catalog_edits_are_quiet_even_with_one_new_release(self):
        # Includes the two duration changes seen in production, plus four
        # simulated catalog edits for the old companion courses.
        items = [course(i, contentType="article") for i in (64, 70, 80, 90)]
        items.extend([course(166, duration="24:49"), course(170, duration="08:27")])
        self.catalog(*items)
        items[0]["title"] = "编辑了标题"
        items[1]["description"] = "新版说明"
        items[2]["category"] = "advanced"
        items[3]["youtubeId"] = "replacement"
        items[4]["duration"] = "24:48"
        items[5]["duration"] = "8:27"
        items.append(course(175, title="真正的新视频"))
        result = self.catalog(*items)
        self.assertEqual((result["updated"], result["new"]), (6, 1))
        self.workers()
        self.enqueue()
        self.catalog(*items)
        self.enqueue()
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("真正的新视频", self.messages()[0])
        self.assertEqual(self.downloads.status()["jobs"], {"pending": 1})
        self.assertEqual(self.downloads.status()["latest_job"]["video_id"], 175)
        filtered = [e for e in self.store.events() if e["type"] == "batch_filtered"]
        self.assertEqual([e["details"]["ids"] for e in filtered], [[64, 70, 80, 90, 166, 170]])
        self.assertEqual(self.videos.listing(10)[1]["duration"], "8:27")

    def test_legacy_events_and_duplicate_new_ids_do_not_replay_across_restart(self):
        self.catalog()
        self.catalog(course(175))
        self.enqueue()
        with self.store.connect() as db:
            video = self.videos.listing()[0]
            self.store._event(db, now(), "video_updated", video=video)
            self.store._event(db, now(), "video_new", video={**video, "title": "改标题"})
            self.store._event(db, now(), "video_updated", video={**video, "id": 170})
        self.workers()
        self.enqueue()
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(self.downloads.status()["jobs"], {"pending": 1})
        self.assertEqual(self.downloads.status()["latest_job"]["video_id"], 175)

    def test_only_first_stream_for_announced_release_enqueues_a_file(self):
        old = course(166, hasStreamVideo=False, youtubeId="old")
        fresh = course(175, hasStreamVideo=False, youtubeId="new")
        self.catalog(old)
        self.catalog(old, fresh)
        self.enqueue()
        self.assertEqual(self.downloads.status()["jobs"], {})
        self.assertEqual(len(self.messages()), 1)
        self.videos = VideoMonitor(Store(self.config))
        for playable in (True, False, True):
            old["hasStreamVideo"] = fresh["hasStreamVideo"] = playable
            self.catalog(old, fresh)
            self.enqueue()
        self.assertEqual(self.downloads.status()["jobs"], {"pending": 1})
        self.assertEqual(self.downloads.status()["latest_job"]["video_id"], 175)
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(sum(e["type"] == "video_stream_ready" for e in self.store.events()), 1)

    def test_manual_requests_do_not_fork_a_live_job(self):
        self.catalog()
        self.catalog(course(175))
        self.enqueue()
        for state in ("pending", "downloading", "failed"):
            with self.store.connect() as db:
                db.execute("UPDATE video_download_jobs SET status=? WHERE video_id=175", (state,))
            self.downloads.request(175)
            self.enqueue()
            self.assertEqual(self.downloads.status()["jobs"], {state: 1})
        self.assertEqual(len(self.messages()), 1)

    def test_bulk_stream_import_and_missing_historical_dates_stay_quiet(self):
        self.catalog(course(1, createdAt=""))
        self.catalog(*(course(i, createdAt="") for i in range(10, 16)))
        self.enqueue()
        self.assertEqual(self.messages(), [])
        for i in range(20, 26):
            self.catalog(course(i, hasStreamVideo=False, youtubeId=str(i)))
        self.enqueue()
        self.assertEqual(len(self.messages()), 6)
        self.catalog(*(course(i) for i in range(20, 26)))
        self.enqueue()
        self.assertEqual(self.downloads.status()["jobs"], {})
        self.assertEqual(len(self.messages()), 6)
        self.assertEqual(self.store.events()[0]["type"], "batch_filtered")

    def test_bulk_id_changes_preserve_later_publications_and_manual_download(self):
        self.ingest([post(1, "基线")])
        self.catalog(course(1))
        posts = [post(i, "旧帖") for i in range(10, 16)]
        videos = [course(i) for i in range(10, 16)]
        self.ingest(posts + [post(99, "新图文", createdAt="2026-10-24T03:00:00Z")])
        self.catalog(*videos, course(99, title="新课程", createdAt="2026-10-24 03:00:00"))
        self.enqueue()
        texts = self.messages()
        self.assertEqual(len(texts), 2)
        self.assertIn("新图文", texts[0])
        self.assertIn("新课程", texts[1])
        self.assertEqual(self.downloads.status()["jobs"], {"pending": 1})
        self.downloads.request(12)
        self.enqueue()
        self.assertEqual(self.downloads.status()["jobs"], {"pending": 2})
        self.assertEqual(self.downloads.status()["latest_job"]["video_id"], 12)
        self.assertEqual(self.messages(), texts)

    def test_metadata_whitespace_and_image_order_are_quiet_but_content_is_not(self):
        a, b = {"id": "A"}, {"id": "B"}
        self.ingest([post(1, "价格  100\n关注", images=[a,b])])
        self.ingest([post(1, "  价格 100   关注 ", images=[b,{**a, "thumb": "new"}],
                          editedAt="2026-10-25T12:00:00Z", textLength=30, likes=25, views=80)])
        self.enqueue()
        self.assertEqual(self.messages(), [])
        self.ingest([post(1, "价格 101 关注", images=[a,b])])
        self.enqueue()
        self.ingest([post(1, "价格 101 关注", images=[a,{"id": "C"}])])
        self.enqueue()
        self.assertEqual(len(self.messages()), 2)
        self.assertEqual(len(self.store.revisions(1)), 3)

    @patch("tradingx_monitor.store.now", return_value="2026-12-12T08:45:12Z")
    def test_bulk_edits_keep_revisions_and_do_not_leak_into_delayed_notifications(self, _clock):
        self.ingest([post(i, "旧帖") for i in range(1, 6)])
        self.ingest([post(6, "发布版")])
        edited = [post(i, "批量编辑") for i in range(1, 7)]
        self.ingest(edited + [post(7, "同轮新帖")])
        self.enqueue()
        messages = self.messages()
        self.assertEqual(len(messages), 2)
        self.assertIn("发布版", messages[0])
        self.assertIn("同轮新帖", messages[1])
        self.assertNotIn("批量编辑", "".join(messages))
        self.assertEqual(self.store.revisions(6)[0]["post"]["text"], "批量编辑")
        self.assertEqual(self.store.events()[0]["details"]["count"], 6)
        self.ingest(edited)
        self.enqueue()
        self.assertEqual(self.messages(), messages)
        self.ingest([post(i, "正常编辑") for i in range(1, 6)])
        self.enqueue()
        self.assertEqual(len(self.messages()), 7)

    def test_restricted_metadata_and_unlock_do_not_create_edit_pushes(self):
        self.ingest([post(1, "会员正文")])
        self.ingest([post(1, images=[])])
        self.ingest([post(1, textLength=500, editedAt="2026-10-25T12:00:00Z")])
        self.ingest([post(1, "会员正文")])
        self.enqueue()
        self.assertEqual(self.messages(), [])
        self.assertEqual([e["type"] for e in self.store.events()], ["unlocked", "baseline"])

    def test_restart_retires_only_metadata_work_and_skips_completed_update_files(self):
        with self.store.connect() as db:
            for n, status in enumerate(("pending", "failed", "downloading", "ready", "downloading"), 1):
                kind = "video_download_requested" if n == 5 else "video_updated"
                self.store._event(db, now(), kind, video={"id": n})
                db.execute("""INSERT INTO video_download_jobs(event_id,video_id,video_json,status,asset_key,updated_at)
                              VALUES(?,?,?,?,?,?)""", (n, n, encode({"id": n}), status, str(n), now()))
            db.execute("INSERT INTO video_files VALUES ('4',4,'4.mp4',9,'checksum',60,1280,720,1,?)", (now(),))
            for n, status in enumerate(("pending", "sent", "uncertain"), 1):
                db.execute("""INSERT INTO qq_outbox(event_id,part,group_openid,content,status,updated_at,message_type)
                              VALUES(?,1,'test_group','old',?,?,'video')""", (n, status, now()))
                db.execute("""INSERT INTO telegram_outbox(event_id,part,target_key,chat_id,content,status,updated_at,message_type)
                              VALUES(?,1,'old','12345','old',?,?,'video')""", (n, status, now()))
        for _ in range(2):
            self.workers()
            self.downloads.recover()
            self.qq.recover()
            self.tg.recover()
            self.enqueue()
        self.assertEqual(self.downloads.status()["jobs"], {"pending": 1, "cancelled": 3, "ready": 1})
        self.assertEqual(self.downloads.status()["latest_job"]["video_id"], 5)
        for queue in (self.qq, self.tg):
            self.assertEqual(queue.status()["outbox"], {"cancelled": 1, "uncertain": 1, "sent": 1})

    def test_different_asset_keys_with_same_file_contents_are_sent_once_per_destination(self):
        self.catalog()
        self.catalog(course(180), course(181))
        self.enqueue()
        with self.store.connect() as db:
            for n in (180, 181):
                db.execute("UPDATE video_download_jobs SET asset_key=?,status='ready' WHERE video_id=?", (str(n), n))
                db.execute("INSERT INTO video_files VALUES (?,?,?,9,'same_hash',60,1280,720,1,?)",
                           (str(n), n, str(n) + ".mp4", now()))
        self.enqueue()
        self.workers()
        self.enqueue()
        for table in ("qq_outbox", "telegram_outbox"):
            with self.store.connect() as db:
                counts = dict(db.execute(f"SELECT message_type,count(*) FROM {table} GROUP BY message_type"))
                self.assertEqual(counts, {"video": 2, "video_file": 1})
