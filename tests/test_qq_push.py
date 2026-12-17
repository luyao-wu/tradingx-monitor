import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, Mock
from urllib.error import HTTPError
from urllib.request import urlopen
from io import BytesIO

from tradingx_monitor.config import Config
from tradingx_monitor.qq_push import QQAPI, QQError, QQQueue, format_parts, load_settings, save_settings
from tradingx_monitor.store import Store, now
from tradingx_monitor.web import make_server
from test_monitor import post, snapshot


class QQPushTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config = Config(root=Path(self.temp.name), port=0)
        self.store = Store(self.config)
        save_settings(self.config, {"appid":"123456", "target_group_number":"123456789", "target_group_name":"测试群", "group_openid":"", "enabled":False, "events":["new_post","updated"]})
        self.queue = QQQueue(self.store)

    def tearDown(self):
        self.temp.cleanup()

    def ingest(self, rows):
        self.store.success(snapshot(rows, viewer="member",auth_configured=True), now())

    def bind(self):
        self.assertTrue(self.queue.bind("opaque_group_openid", self.queue.binding_command()))

    def test_only_confirmed_placeholders_get_one_backfill_even_after_restart(self):
        from test_images import pictured
        self.ingest([post(9)])
        self.bind()
        self.ingest([post(1), post(9)])
        self.queue.enqueue()
        api = Mock()
        api.send.return_value = "ack"
        self.assertFalse(self.queue.deliver_one(api,"files"))
        self.assertTrue(self.queue.deliver_one(api,"posts"))
        self.assertEqual(self.queue.status()["pending_unlocks"],1)
        self.ingest([pictured("完整内容"), post(9,"旧帖")])
        self.queue = QQQueue(self.store)
        self.queue.recover()
        self.queue.enqueue()
        self.queue.enqueue()
        self.assertEqual(self.queue.status()["outbox"],{"sent":1,"pending":2})
        self.assertTrue(self.queue.deliver_one(api))
        self.assertIn("TradingX 补发 #1",api.send.call_args.args[1])
        self.assertEqual(self.queue.status()["pending_unlocks"],0)
        self.ingest([post(1)])
        self.ingest([pictured("完整内容")])
        self.queue.enqueue()
        self.assertEqual(self.queue.status()["outbox"],{"sent":2,"pending":1})
        self.ingest([post(2,"第二条")])
        self.queue.enqueue()
        self.assertTrue(self.queue.deliver_one(api,"posts"))
        self.assertIn("第二条",api.send.call_args.args[1])
        self.assertFalse(self.queue.deliver_one(api))
        self.assertTrue(self.queue.status()["waiting_image"])

    def test_backfill_status_only_complete_when_receipt_arrives(self):
        self.ingest([])
        self.bind()
        self.ingest([post(1),post(2)])
        api=Mock()
        api.send.side_effect=["ok","ok","ok",QQError("lost",True)]
        self.queue.enqueue()
        self.queue.deliver_one(api)
        self.queue.deliver_one(api)
        self.assertEqual(self.queue.status()["backfills"]["waiting"],2)
        self.ingest([post(1,"body"),post(2,"more")])
        self.queue.enqueue()
        self.assertEqual(self.queue.status()["backfills"]["sending"],2)
        self.queue.deliver_one(api)
        self.queue.deliver_one(api)
        self.assertEqual(self.queue.status()["backfills"],{"waiting":0,"sending":0,"delivered":1,"uncertain":1,"failed":0})

    def test_uncertain_placeholder_does_not_block_or_trigger_unlock(self):
        self.ingest([])
        self.bind()
        self.ingest([post(1),post(2,"正常")])
        self.queue.enqueue()
        api = Mock()
        api.send.side_effect = [QQError("timeout",True),"ack"]
        self.assertFalse(self.queue.deliver_one(api))
        self.assertTrue(self.queue.deliver_one(api))
        self.ingest([post(1,"恢复")])
        self.queue.enqueue()
        self.assertFalse(self.queue.deliver_one(api))
        self.assertEqual(self.queue.status()["outbox"],{"sent":1,"uncertain":1})

    def test_unlock_before_ack_waits_for_confirmation_and_original_target(self):
        self.ingest([])
        self.bind()
        self.ingest([post(1)])
        self.queue.enqueue()
        self.ingest([post(1,"恢复")])
        self.queue.enqueue()
        self.assertEqual(self.queue.status()["outbox"],{"pending":1})
        api = Mock()
        api.send.return_value = "ok"
        self.assertTrue(self.queue.deliver_one(api))
        settings = load_settings(self.config)
        save_settings(self.config,dict(settings,group_openid="another_group"))
        self.queue.enqueue()
        self.assertFalse(self.queue.deliver_one(api))
        save_settings(self.config,settings)
        self.queue.enqueue()
        self.assertTrue(self.queue.deliver_one(api))
        self.assertIn("补发",api.send.call_args.args[1])

    def test_binding_rejects_wrong_command_raw_number_and_rebinding(self):
        self.assertFalse(self.queue.bind("other_openid","wrong command"))
        self.assertFalse(self.queue.bind("123456789",self.queue.binding_command()))
        self.bind()
        self.assertFalse(self.queue.bind("other_openid",self.queue.binding_command()))
        self.assertEqual(load_settings(self.config)["group_openid"],"opaque_group_openid")

    def test_dashboard_hides_target_while_cli_and_real_binding_keep_original_configuration(self):
        settings = load_settings(self.config)
        settings["target_group_name"] = "PRIVATE_TARGET_MARKER"
        save_settings(self.config, settings)
        cli = self.queue.status()
        self.assertEqual(cli["target_group_name"], "PRIVATE_TARGET_MARKER")
        self.assertIn(settings["target_group_number"], cli["binding_command"])
        server = make_server(self.config, self.store)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{server.server_port}/api/qq/status") as response:
                dashboard = json.load(response)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        payload = json.dumps(dashboard, ensure_ascii=False)
        for private_value in (settings["target_group_name"], settings["target_group_number"], cli["binding_command"]):
            self.assertNotIn(private_value, payload)
        self.assertEqual(dashboard["target_label"], "机器人对话框")
        self.assertTrue(dashboard["binding_required"])
        self.assertNotIn("target_group_name", dashboard)
        self.assertNotIn("target_group_number", dashboard)
        self.assertNotIn("binding_command", dashboard)
        self.assertFalse(self.queue.bind(settings["target_group_number"], cli["binding_command"]))
        self.assertTrue(self.queue.bind("opaque_privacy_group", cli["binding_command"]))
        current = load_settings(self.config)
        self.assertEqual(current["target_group_name"], settings["target_group_name"])
        self.assertEqual(current["target_group_number"], settings["target_group_number"])
        self.assertEqual(current["group_openid"], "opaque_privacy_group")
        self.assertFalse(self.queue.status(redact_target=True)["binding_required"])

    def test_activation_skips_old_posts_but_new_and_edits_are_queued(self):
        self.ingest([post(1,"旧帖")])
        self.bind()
        self.queue.enqueue()
        self.assertEqual(self.queue.status()["outbox"],{})
        self.ingest([post(2,"新帖"),post(1,"旧帖")])
        self.queue.enqueue()
        self.queue.enqueue()
        self.assertEqual(self.queue.status()["outbox"],{"pending":1})
        api=Mock();api.send.return_value="ack-1"
        self.assertTrue(self.queue.deliver_one(api))
        self.assertFalse(self.queue.deliver_one(api))
        api.send.assert_called_once()
        self.assertEqual(api.send.call_args.args[0],"opaque_group_openid")
        self.assertIn("新帖",api.send.call_args.args[1])
        self.ingest([post(2,"编辑后的新帖"),post(1,"旧帖")])
        self.queue.enqueue()
        self.assertEqual(self.queue.status()["outbox"],{"pending":1,"sent":1})

    def test_network_diagnostics_preserve_uncertainty_only_for_final_send(self):
        from urllib.error import URLError
        import socket
        opener=Mock()
        api=QQAPI(self.config,opener=opener)
        for cause,code in ((TimeoutError("secret"),"network_timeout"),
                           (URLError(socket.gaierror("secret")),"network_dns"),
                           (ConnectionResetError("secret"),"network_connection")):
            opener.open.side_effect=cause
            for sending in [False,True]:
                with self.assertRaises(QQError) as raised:
                    api._request("/mock",authenticated=False,sending=sending)
                self.assertEqual(raised.exception.code,code)
                self.assertEqual(raised.exception.uncertain,sending)

    def test_qq_report_contains_only_safe_image_details(self):
        self.ingest([])
        self.bind()
        self.ingest([post(125,"private post")])
        self.queue.enqueue()
        with self.store.connect() as db:
            db.execute("""UPDATE qq_outbox SET message_type='image',status='uncertain',
                       content='TradingX #125 配图 2/2',error_code='network_error'""")
        details=self.queue.status(redact_target=True)["isolated_details"]
        self.assertEqual(details,[dict(id=1,post_id=125,message_type="image",status="uncertain",
                         error_code="network_error",image_index=2,image_count=2)])
        with self.store.connect() as db:
            db.execute("UPDATE qq_outbox SET content='secret text',error_code='private/secret'")
        self.assertNotIn("secret",str(self.queue.status()["isolated_details"]))

    def test_uncertain_delivery_is_not_automatically_repeated(self):
        self.ingest([]);self.bind()
        self.ingest([post(1,"新帖")]);self.queue.enqueue()
        api=Mock();api.send.side_effect=QQError("network_error",True)
        self.assertFalse(self.queue.deliver_one(api))
        self.assertFalse(self.queue.deliver_one(api))
        self.assertEqual(api.send.call_count,1)
        self.assertEqual(self.queue.status()["outbox"],{"uncertain":1})
        self.assertEqual(self.queue.status()["last_error"],"network_error")

    def test_interrupted_send_is_marked_uncertain_on_restart(self):
        self.ingest([]);self.bind();self.ingest([post(1,"新帖")]);self.queue.enqueue()
        with self.store.connect() as db:
            db.execute("UPDATE qq_outbox SET status='sending'")
        self.queue.recover()
        self.assertEqual(self.queue.status()["outbox"],{"uncertain":1})

    def test_failed_active_test_stays_visible_after_reconnect_until_test_succeeds(self):
        self.bind()
        api=Mock();api.send.side_effect=QQError("40034105")
        with self.assertRaises(QQError):
            self.queue.send_test(api)
        with self.store.connect() as db:
            self.store._update(db, qq_connection="connected", qq_last_error=None)
        self.assertEqual(self.queue.status()["last_error"],"40034105")
        self.assertFalse(self.queue.status()["active_send_verified"])
        api.send.side_effect=None;api.send.return_value="active-test-ack"
        self.assertEqual(self.queue.send_test(api),"active-test-ack")
        self.assertIsNone(self.queue.status()["last_error"])
        self.assertTrue(self.queue.status()["active_send_verified"])
        self.assertIsNotNone(self.queue.status()["last_test"])

    def test_long_text_is_split_without_dropping_body_and_locked_text_is_omitted(self):
        body="完整正文测试"*700
        parts=format_parts(post(1,body),"new_post")
        self.assertGreater(len(parts),1)
        self.assertTrue(all(len(p)<1800 for p in parts))
        recovered=''.join(p.split('\n\n',1)[1].rsplit('\n\n',1)[0] for p in parts)
        self.assertEqual(recovered,body)
        locked=post();locked['text']='不应发送的占位文字'
        self.assertNotIn('不应发送的占位文字',format_parts(locked,'new_post')[0])

    def test_api_uses_current_official_domain_and_never_exposes_secret(self):
        secret=self.config.root/'secrets'/'qq_app_secret'
        secret.write_text('fake-test-app-secret');secret.chmod(0o600)
        opener=MagicMock()
        opener.open.return_value.__enter__.return_value.read.side_effect=[b'{"access_token":"fake-test-access-token","expires_in":7200}',b'{"id":"message-ack"}']
        api=QQAPI(self.config,opener=opener)
        self.assertEqual(api.send('opaque_group_openid','test message'),'message-ack')
        requests=[call.args[0] for call in opener.open.call_args_list]
        self.assertEqual(requests[0].full_url,'https://api.bot.qq.com/app/getAppAccessToken')
        self.assertEqual(json.loads(requests[0].data)['clientSecret'],'fake-test-app-secret')
        self.assertEqual(requests[1].headers['Authorization'],'QQBot fake-test-access-token')
        self.assertNotIn('fake-test-app-secret',json.dumps(self.queue.status()))
        with self.assertRaises(QQError):api.send('123456789','test')

    def test_remote_error_is_sanitized_and_missing_ack_is_uncertain(self):
        opener=MagicMock()
        opener.open.side_effect=HTTPError('https://api.bot.qq.com/test',403,'private error',{},BytesIO(b'{"code":40034105,"message":"private-sensitive-data"}'))
        api=QQAPI(self.config,opener=opener);api.token='fake';api.token_until=10**12
        with self.assertRaises(QQError) as error:api.send('opaque_group_openid','test')
        self.assertEqual(error.exception.code,'40034105')
        self.assertNotIn('private-sensitive-data',str(error.exception))
        opener=MagicMock();opener.open.return_value.__enter__.return_value.read.return_value=b'{}'
        api=QQAPI(self.config,opener=opener);api.token='fake';api.token_until=10**12
        with self.assertRaises(QQError) as error:api.send('opaque_group_openid','test')
        self.assertTrue(error.exception.uncertain)


if __name__=='__main__':unittest.main()
