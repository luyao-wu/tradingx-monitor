import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tradingx_monitor.client import FetchError
from tradingx_monitor.config import Config
from tradingx_monitor.qq_push import QQAPI, QQError, QQQueue, save_settings
from tradingx_monitor.store import Store
from tradingx_monitor.weekly import catalogue, sync


def issue(n):
    return {"id": f"00000000-0000-4000-8000-{n:012d}", "title": f"Glassnode 链上周报第 {n} 周",
            "publishedDate": f"2026-12-{n-40:02d}", "status": "published"}


def build(client, token, report, blocks, path):
    path.write_bytes(b"%PDF-test")
    return 1, 0


class WeeklyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Config(root=Path(temp.name))
        self.store = Store(self.config)
        self.settings = {"appid":"1234", "target_group_number":"12345", "group_openid":"bound",
                         "target_group_name":"test", "enabled":True, "events":["new_post"]}
        save_settings(self.config, self.settings)
        self.queue = QQQueue(self.store)
        self.client = Mock()
        self.items = [dict(issue(50), title="Glassnode 链上周报第 50周"), issue(49),
                      dict(issue(48), title="其他分享"), dict(issue(47), status="draft")]
        self.client._get.side_effect = self.get
        token = patch("tradingx_monitor.weekly.read_token", return_value="local")
        token.start()
        self.addCleanup(token.stop)

    def get(self, url, token):
        if "?id=" in url:
            item = next(a for a in self.items if url.endswith(a["id"]))
            return {"article":dict(item, blocks=[{"type":"paragraph", "text":"中文正文"}])}
        return {"total":len(self.items), "articles":self.items}

    def poll(self, enable=False, renderer=build):
        return sync(self.store, enable=enable, builder=renderer, client=self.client)["queued_weeks"]

    def test_history_order_and_repeat_polls_across_restart(self):
        with self.assertRaises(FetchError):
            self.poll()
        self.assertEqual(self.poll(True), [49,50])
        self.items[0].update(viewCount=999, revision=2)
        self.queue = QQQueue(self.store)
        self.queue.recover()
        self.assertEqual(self.poll(True), [])
        self.items.insert(0, issue(51))
        self.assertEqual(self.poll(), [51])
        api = Mock()
        api.send_pdf.return_value = "receipt"
        self.assertFalse(self.queue.deliver_one(api, "posts"))
        for week in (49,50,51):
            self.assertTrue(self.queue.deliver_one(api, "files"))
            self.assertIn(f"第{week}周", api.send_pdf.call_args.args[1])
        self.assertEqual(self.queue.status()["sent_weekly_pdfs"], 3)
        self.assertFalse(self.queue.deliver_one(api))

    def test_incomplete_render_never_queued_and_target_change_stops(self):
        with self.assertRaises(FetchError):
            self.poll(True, lambda *a: (1,2))
        self.assertEqual(self.queue.status()["outbox"], {})
        self.assertEqual(self.poll(), [49,50])
        save_settings(self.config, dict(self.settings, group_openid="other"))
        with self.assertRaises(FetchError):
            self.poll()
        self.assertFalse(self.queue.deliver_one(Mock()))

    def test_ambiguous_result_not_replayed(self):
        self.items = self.items[:1]
        self.poll(True)
        api = Mock()
        api.send_pdf.side_effect = QQError("network_timeout", True)
        self.assertFalse(self.queue.deliver_one(api))
        self.assertEqual(self.poll(), [])
        self.assertFalse(self.queue.deliver_one(api))
        api.send_pdf.assert_called_once()
        self.assertEqual(self.queue.status()["outbox"], {"uncertain":1})

    def test_pagination_and_invalid_id(self):
        self.client._get.side_effect = [{"articles":[issue(50)], "total":2},
                                        {"articles":[issue(49)], "total":2}]
        self.assertEqual([r["week"] for r in catalogue(self.client,"")], [49,50])
        self.client._get.side_effect = [{"articles":[dict(issue(48),id="../bad")],"total":1}]
        with self.assertRaises(FetchError):
            catalogue(self.client,"")

    def test_pdf_always_uploaded_as_file_with_checksum(self):
        path = self.config.root / "test.pdf"
        path.write_bytes(b"%PDF-test")
        api = QQAPI(self.config)
        api._request = Mock(side_effect=[{"file_info":"f"}, {"id":"receipt"}])
        with self.assertRaises(QQError):
            api.send_pdf("bound", path.name, path, "", expected_sha256="wrong")
        api._request.assert_not_called()
        result = api.send_pdf("bound", path.name, path, "", expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(result, "receipt")
        self.assertEqual(api._request.call_args_list[0].args[1]["file_type"], 4)

    def test_pdf_preserves_text_chart_caption_and_source(self):
        try:
            import pymupdf as pdf
        except ImportError:
            self.skipTest("optional weekly renderer")
        from tradingx_monitor.weekly_pdf import render
        report = {"id":issue(50)["id"], "week":50, "date":"2026-12-15", "title":"周报"}
        path = self.config.root / "report.pdf"
        pix = pdf.Pixmap(pdf.csRGB, pdf.IRect(0,0,100,50), False)
        pix.clear_with(128)
        blocks = [{"type":"heading", "text":"本期要点"}, {"type":"paragraph","text":"中文正文"},
                  {"type":"image","id":"sample","caption":"图表说明"}]
        self.assertEqual(render(report, blocks, lambda key: pix.tobytes("png"), path), (1,1))
        with pdf.open(path) as doc:
            self.assertIn("图表说明", doc[0].get_text())
            self.assertIn("中文正文", doc[0].get_text())
            self.assertTrue(doc[0].get_links()[0]["uri"].endswith("/sharing/" + report["id"]))
