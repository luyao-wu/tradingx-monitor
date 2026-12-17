"""QQ official API, persisted delivery queue, and explicit group binding."""
from datetime import datetime, timezone
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener
from zoneinfo import ZoneInfo

from .client import FetchError, NoRedirect, network_kind
from .images import ImageArchive, MAX_IMAGE_BYTES
from .store import encode, now
from .video_delivery import VideoDelivery


API = "https://api.bot.qq.com"


class QQError(Exception):
    def __init__(self, code, uncertain=False):
        super().__init__(f"QQ 接口错误（{code}）")
        self.code = str(code)
        self.uncertain = uncertain


def load_settings(config):
    filename = config.root / "qq_bot.json"
    data = json.loads(filename.read_text()) if filename.exists() else {}
    if not isinstance(data, dict):
        raise QQError("invalid_config")
    for key in ("appid", "target_group_number"):
        if not isinstance(data.get(key), str) or not data[key].isdigit():
            raise QQError("invalid_config")
    if not isinstance(data.get("group_openid", ""), str) or not re.fullmatch(r"[A-Za-z0-9_-]{0,128}", data.get("group_openid", "")):
        raise QQError("invalid_group_openid")
    events = data.get("events", [])
    if type(data.get("enabled", False)) is not bool or not isinstance(events, list) or any(event not in ("new_post", "updated", "video_new", "video_updated") for event in events):
        raise QQError("invalid_config")
    if type(data.get("send_images", True)) is not bool:
        raise QQError("invalid_config")
    if type(data.get("send_video_files", False)) is not bool:
        raise QQError("invalid_config")
    return data


def save_settings(config, data):
    filename = config.root / "qq_bot.json"
    temporary = filename.with_suffix(".tmp")
    descriptor = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    os.replace(temporary, filename)


def configure_settings(config, appid, group_number, group_name, secret, send_video_files=False):
    """Create a fresh, disabled bot configuration without replacing existing files."""
    filename = config.root / "qq_bot.json"
    secret_file = config.root / "secrets" / "qq_app_secret"
    if filename.exists() or secret_file.exists():
        raise QQError("configuration_exists")
    if (not isinstance(appid, str) or not appid.isascii() or not appid.isdigit()
            or not isinstance(group_number, str) or not group_number.isascii() or not group_number.isdigit()
            or not isinstance(group_name, str) or not group_name.strip() or len(group_name) > 80
            or any(ord(char) < 32 for char in group_name)
            or not isinstance(secret, str) or not secret or len(secret) > 1024
            or any(char.isspace() for char in secret) or type(send_video_files) is not bool):
        raise QQError("invalid_configuration")
    settings = {"appid": appid, "target_group_number": group_number,
                "target_group_name": group_name.strip(), "group_openid": "", "enabled": False,
                "send_images": True, "send_video_files": send_video_files,
                "events": ["new_post", "updated", "video_new"]}
    temporary_files, published = [], []
    try:
        for destination, content in ((secret_file, secret), (filename, json.dumps(settings, ensure_ascii=False, indent=2) + "\n")):
            descriptor, temporary = tempfile.mkstemp(prefix=".qq-setup-", suffix=".tmp", dir=destination.parent)
            temporary_files.append(temporary)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            # Publish a complete file atomically; a concurrent setup cannot be overwritten.
            os.link(temporary, destination)
            published.append(destination)
    except BaseException:
        for destination in published:
            destination.unlink(missing_ok=True)
        raise
    finally:
        for temporary in temporary_files:
            Path(temporary).unlink(missing_ok=True)
    return {"configured": True, "appid": appid, "target_group_name": settings["target_group_name"],
            "target_group_number": group_number, "enabled": False,
            "send_video_files": send_video_files, "secret_displayed": False}


def read_secret(config):
    filename = config.root / "secrets" / "qq_app_secret"
    if not filename.exists():
        raise QQError("secret_missing")
    if filename.stat().st_mode & 0o077:
        raise QQError("secret_permissions")
    value = filename.read_text().strip()
    if not value or any(c.isspace() for c in value) or len(value) > 1024:
        raise QQError("invalid_secret")
    return value


class SendPacer:
    """Serialize final message starts across independent text and upload lanes."""
    def __init__(self, interval=5):
        self.interval = interval
        self.next_start = 0
        self.lock = threading.Lock()

    def wait(self):
        with self.lock:
            delay = self.next_start - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self.next_start = time.monotonic() + self.interval


class QQAPI:
    def __init__(self, config, settings=None, opener=None, pacer=None, auth=None):
        self.pacer = pacer
        self.auth = auth or self
        self.token_lock = threading.RLock()
        self.config = config
        self.settings = settings or load_settings(config)
        self.opener = opener or build_opener(NoRedirect())
        self.token = None
        self.token_until = 0

    def _request(self, path, body=None, authenticated=True, sending=False, timeout=20):
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if authenticated:
            headers["Authorization"] = "QQBot " + self.access_token()
        if sending and self.pacer:
            self.pacer.wait()
        request = Request(API + path, data=encode(body).encode() if body is not None else None,
                          headers=headers, method="POST" if body is not None else "GET")
        try:
            with self.opener.open(request, timeout=timeout) as response:
                raw = response.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise QQError("response_too_large", sending)
        except HTTPError as error:
            try:
                payload = json.loads(error.read(64 * 1024))
                code = payload.get("code", error.code)
                code = code if type(code) is int else error.code
            except (ValueError, AttributeError):
                code = error.code
            if error.code == 401 and authenticated:
                with self.auth.token_lock:
                    if headers["Authorization"] == "QQBot " + (self.auth.token or ""):
                        self.auth.token = None
            raise QQError(code) from None
        except (URLError, OSError, TimeoutError) as error:
            kind = network_kind(error)
            code = "network_error" if kind == "network" else "network_" + kind
            raise QQError(code, sending) from None
        except Exception as error:
            if isinstance(error, QQError):
                raise
            raise QQError("request_failed", sending) from None
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise QQError("invalid_response", sending) from None
        if not isinstance(payload, dict):
            raise QQError("invalid_response", sending)
        if payload.get("code") not in (None, 0):
            code = payload["code"] if type(payload["code"]) is int else "api_error"
            raise QQError(code)
        return payload

    def access_token(self):
        with self.auth.token_lock:
            return self.auth._access_token()

    def _access_token(self):
        if self.token and time.time() < self.token_until:
            return self.token
        data = self._request("/app/getAppAccessToken", {"appId": self.settings["appid"],
                             "clientSecret": read_secret(self.config)}, authenticated=False)
        if not isinstance(data.get("access_token"), str) or not data["access_token"]:
            raise QQError("token_invalid")
        try:
            lifetime = int(data["expires_in"])
        except (KeyError, ValueError, TypeError):
            raise QQError("token_invalid") from None
        self.token = data["access_token"]
        self.token_until = time.time() + max(1, lifetime - 60)
        return self.token

    def send(self, group_openid, content, reply_id=None):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", group_openid) or group_openid == self.settings["target_group_number"]:
            raise QQError("group_not_bound")
        payload = {"msg_type": 0, "content": content}
        if reply_id:
            payload["msg_id"] = reply_id
        data = self._request(f"/v2/groups/{quote(group_openid, safe='')}/messages", payload, sending=True)
        if not isinstance(data.get("id"), str) or not data["id"]:
            raise QQError("send_ack_missing", True)
        return data["id"]

    def send_image(self, group_openid, filename, image, caption=""):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", group_openid) or group_openid == self.settings["target_group_number"]:
            raise QQError("group_not_bound")
        if not 0 < len(image) <= MAX_IMAGE_BYTES:
            raise QQError("image_too_large")
        group_path = "/v2/groups/" + quote(group_openid, safe="")
        body = {"file_type": 1, "file_name": filename, "srv_send_msg": False}
        if len(image) <= 3_500_000:
            body["file_data"] = base64.b64encode(image).decode("ascii")
        else:
            prepared = self._request(group_path + "/upload_prepare", {
                "file_type": 1, "file_name": filename, "file_size": str(len(image)),
                "md5": hashlib.md5(image).hexdigest(), "sha1": hashlib.sha1(image).hexdigest(),
                "md5_10m": hashlib.md5(image[:10002432]).hexdigest()})
            upload_id, parts = prepared.get("upload_id"), prepared.get("parts")
            if not isinstance(upload_id, str) or not isinstance(parts, list) or not 1 <= len(parts) <= 100:
                raise QQError("invalid_upload_prepare")
            first_index = parts[0].get("index") if isinstance(parts[0],dict) else None
            if type(first_index) is not int or first_index not in (0,1):raise QQError("invalid_upload_part")
            offset = 0
            for index, part in enumerate(parts):
                try:
                    size = int(part.get("block_size", prepared.get("block_size", "0")))
                    signed_url = part["presigned_url"]
                    url = urlsplit(signed_url)
                    hostname = url.hostname or ""
                    if (part["index"] != index + first_index or size <= 0 or size > MAX_IMAGE_BYTES
                            or url.scheme != "https" or url.username or url.password
                            or url.port not in (None, 443)
                            or not any(hostname.endswith(suffix) for suffix in (".myqcloud.com", ".tencentcos.cn"))):
                        raise ValueError()
                    chunk = image[offset:offset + size]
                    if not chunk:
                        raise ValueError()
                except (KeyError, TypeError, ValueError, AttributeError):
                    raise QQError("invalid_upload_part") from None
                # The QQ token and member token are never attached to a COS upload URL.
                try:
                    with self.opener.open(Request(signed_url, data=chunk, method="PUT",
                                                  headers={"Content-Type": "application/octet-stream"}), timeout=20) as response:
                        response.read(1024)
                except Exception:
                    raise QQError("image_part_upload_failed") from None
                self._request(group_path + "/upload_part_finish", {"upload_id": upload_id,
                    "part_index": part["index"], "block_size": str(len(chunk)), "md5": hashlib.md5(chunk).hexdigest()})
                offset += len(chunk)
            if offset != len(image):
                raise QQError("incomplete_upload_parts")
            body["upload_id"] = upload_id
        uploaded = self._request(group_path + "/files", body)
        file_info = uploaded.get("file_info")
        if not isinstance(file_info, str) or not file_info:
            raise QQError("image_upload_ack_missing")
        sent = self._request(group_path + "/messages", {"msg_type": 7,
            "media": {"file_info": file_info}, "content": caption}, sending=True)
        if not isinstance(sent.get("id"), str) or not sent["id"]:
            raise QQError("send_ack_missing", True)
        return sent["id"]

    def send_video(self, group_openid, filename, path, caption="", *, expected_sha256=None):
        return self._send_file(group_openid, filename, path, caption, expected_sha256, video=True)

    def send_pdf(self, group_openid, filename, path, caption, *, expected_sha256):
        return self._send_file(group_openid, filename, path, caption, expected_sha256, video=False)

    def _send_file(self, group_openid, filename, path, caption, expected_sha256, *, video):
        from .video_downloads import QQ_MAX_BYTES
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", group_openid) or group_openid == self.settings["target_group_number"]:
            raise QQError("group_not_bound")
        path = Path(path)
        source = path.stat()
        size = source.st_size
        if not 0 < size <= QQ_MAX_BYTES:raise QQError("video_too_large_for_qq")
        # QQ's >30 MB video soft limit becomes a file; keep the complete readable MP4.
        file_type = 2 if video and size <= 30_000_000 else 4
        group_path = "/v2/groups/" + quote(group_openid, safe="")
        body = {"file_type":file_type,"file_name":filename,"srv_send_msg":False}
        if size <= 3_500_000:
            data = path.read_bytes()
            if expected_sha256 and hashlib.sha256(data).hexdigest() != expected_sha256:
                raise QQError("video_file_checksum_failed")
            body["file_data"] = base64.b64encode(data).decode("ascii")
        else:
            md5, sha1, first_md5 = hashlib.md5(), hashlib.sha1(), hashlib.md5()
            sha256 = hashlib.sha256()
            remaining = 10002432
            with path.open("rb") as handle:
                for chunk in iter(lambda:handle.read(1024 * 1024),b""):
                    md5.update(chunk);sha1.update(chunk);sha256.update(chunk)
                    if remaining > 0:first_md5.update(chunk[:remaining]);remaining -= len(chunk)
            if expected_sha256 and sha256.hexdigest() != expected_sha256:
                raise QQError("video_file_checksum_failed")
            prepared = self._request(group_path + "/upload_prepare", {"file_type":file_type,"file_name":filename,
                "file_size":str(size),"md5":md5.hexdigest(),"sha1":sha1.hexdigest(),"md5_10m":first_md5.hexdigest()})
            upload_id, parts = prepared.get("upload_id"), prepared.get("parts")
            if not isinstance(upload_id,str) or not isinstance(parts,list) or not 1 <= len(parts) <= 200:
                raise QQError("invalid_video_upload_prepare")
            first_index=parts[0].get("index") if isinstance(parts[0],dict) else None
            if type(first_index) is not int or first_index not in (0,1):raise QQError("invalid_video_upload_part")
            offset = 0
            with path.open("rb") as handle:
                for index,part in enumerate(parts):
                    try:
                        part_size = int(part.get("block_size",prepared.get("block_size",0)))
                        signed_url = part["presigned_url"];url = urlsplit(signed_url);host = url.hostname or ""
                        if (part["index"] != index + first_index or not 0 < part_size <= 20 * 1024 * 1024
                            or url.scheme != "https" or url.username or url.password or url.port not in (None,443)
                            or not any(host.endswith(s) for s in (".myqcloud.com",".tencentcos.cn"))):raise ValueError()
                        chunk = handle.read(part_size)
                        if not chunk:raise ValueError()
                    except (KeyError,ValueError,TypeError,AttributeError):raise QQError("invalid_video_upload_part") from None
                    try:
                        with self.opener.open(Request(signed_url,data=chunk,method="PUT",headers={"Content-Type":"application/octet-stream"}),timeout=60) as response:response.read(1024)
                    except Exception:raise QQError("video_part_upload_failed") from None
                    self._request(group_path+"/upload_part_finish",{"upload_id":upload_id,"part_index":part["index"],
                        "block_size":str(len(chunk)),"md5":hashlib.md5(chunk).hexdigest()})
                    offset += len(chunk)
            if offset != size:raise QQError("incomplete_video_upload")
            body["upload_id"] = upload_id
        after = path.stat()
        if (after.st_ino,after.st_size,after.st_mtime_ns) != (source.st_ino,size,source.st_mtime_ns):
            raise QQError("video_file_changed")
        uploaded = self._request(group_path+"/files",body,timeout=60)
        info = uploaded.get("file_info")
        if not isinstance(info,str) or not info:raise QQError("video_upload_ack_missing")
        sent = self._request(group_path+"/messages",{"msg_type":7,"media":{"file_info":info},"content":caption},sending=True)
        if not isinstance(sent.get("id"),str) or not sent["id"]:raise QQError("send_ack_missing",True)
        return sent["id"]


LOCKED_NOTICE = "有新动态，当前会员正文暂不可读，请前往原站查看。"


def format_parts(post, event_type):
    label = "新帖" if event_type == "new_post" else "内容更新"
    body = post.get("text") if not post["locked"] else None
    body = body if body is not None else LOCKED_NOTICE
    chunks = [body[i:i + 1400] for i in range(0, len(body), 1400)] or [""]
    published = datetime.fromisoformat(post["createdAt"].replace("Z", "+00:00")).astimezone(ZoneInfo("Asia/Singapore")).strftime("%Y-%m-%d %H:%M（新加坡时间）")
    parts = []
    for index, chunk in enumerate(chunks, 1):
        split = f"（{index}/{len(chunks)}）" if len(chunks) > 1 else ""
        parts.append(f"TradingX {label} #{post['id']}{split}\n发布于 {published}\n\n{chunk}\n\n配图：{len(post['images'])} 张\n{post['url']}")
    return parts


class QQQueue:
    def __init__(self, store):
        self.store = store
        self.images = ImageArchive(store)
        from .video_downloads import VideoDownloads
        self.video_downloads = VideoDownloads(store)
        self.video_delivery = VideoDelivery("qq")
        with store.connect() as db:
            db.executescript("""CREATE TABLE IF NOT EXISTS qq_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER NOT NULL,
                part INTEGER NOT NULL, group_openid TEXT NOT NULL, content TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL, error_code TEXT, message_id TEXT,
                UNIQUE(event_id,part,group_openid));""")
            db.execute("""CREATE TABLE IF NOT EXISTS qq_backfills (
                group_openid TEXT NOT NULL, post_id INTEGER NOT NULL,
                placeholder_id INTEGER NOT NULL, full_event_id INTEGER,
                PRIMARY KEY(group_openid,post_id))""")
            db.execute("CREATE INDEX IF NOT EXISTS qq_delivery_order ON qq_outbox(status,group_openid,id)")
            db.execute("CREATE INDEX IF NOT EXISTS events_post_kind ON events(post_id,event_type,id)")
            columns = {r[1] for r in db.execute("PRAGMA table_info(qq_outbox)")}
            if "message_type" not in columns:
                db.execute("ALTER TABLE qq_outbox ADD COLUMN message_type TEXT NOT NULL DEFAULT 'text'")
            if "asset_key" not in columns:
                db.execute("ALTER TABLE qq_outbox ADD COLUMN asset_key TEXT")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS qq_image_dedup ON qq_outbox(group_openid,asset_key) WHERE message_type='image'")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS qq_video_file_dedup ON qq_outbox(group_openid,asset_key) WHERE message_type='video_file'")

    def recover(self):
        with self.store.connect() as db:
            self.video_delivery.retire_updates(db)
            db.execute("UPDATE qq_outbox SET status='uncertain',error_code='worker_interrupted' WHERE status='sending'")

    def binding_command(self):
        config = self.store.config
        filename = config.root / "secrets" / "qq_bind_code"
        if not filename.exists():
            descriptor = os.open(filename, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "w") as handle:
                handle.write(secrets.token_hex(8))
        settings = load_settings(config)
        return f"绑定推送 {settings['target_group_number']} {filename.read_text().strip()}"

    def bind(self, group_openid, command):
        settings = load_settings(self.store.config)
        if settings.get("group_openid"):
            return settings["group_openid"] == group_openid
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", group_openid) or group_openid == settings["target_group_number"]:
            return False
        if not secrets.compare_digest(command.strip().encode(), self.binding_command().encode()):
            return False
        # Both changes in the DB transaction ensure no history is replayed after binding.
        with self.store.connect() as db:
            cursor = db.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
            self.store._update(db, qq_event_cursor=cursor, qq_group_openid=group_openid, qq_bound_at=now())
        settings.update(group_openid=group_openid, enabled=True)
        save_settings(self.store.config, settings)
        return True

    def _reconcile_backfills(self, db, settings, state):
        # Only a confirmed send creates a debt. A bulk unlock alone is never a send trigger.
        if "new_post" not in settings["events"] or state.get("viewer") not in ("member", "owner"):
            return
        target = settings["group_openid"]
        rows = db.execute("""SELECT b.post_id, p.current_json, u.id AS event_id
            FROM qq_backfills b JOIN posts p ON p.id=b.post_id
            JOIN events u ON u.id=(SELECT MAX(id) FROM events WHERE post_id=b.post_id AND event_type='unlocked')
            JOIN qq_outbox placeholder ON placeholder.id=b.placeholder_id
            WHERE b.group_openid=? AND b.full_event_id IS NULL AND placeholder.status='sent'
            AND placeholder.group_openid=b.group_openid AND u.id>placeholder.event_id
            ORDER BY u.id""", (target,)).fetchall()
        for row in rows:
            post = json.loads(row["current_json"])
            if post["locked"] or post.get("text") is None:
                continue
            # Do not race a manual backfill, edit, retry or uncertain send. Image uniqueness
            # is enforced independently by qq_image_dedup. One transaction claims all parts.
            existing = db.execute("""SELECT q.event_id FROM qq_outbox q JOIN events e ON e.id=q.event_id
                WHERE q.group_openid=? AND e.post_id=? AND q.message_type='text' AND q.part=1
                AND q.status!='cancelled' AND instr(q.content,?)=0 ORDER BY q.id DESC LIMIT 1""",
                (target, post["id"], LOCKED_NOTICE)).fetchone()
            event_id = existing[0] if existing else row["event_id"]
            if not existing:
                parts = format_parts(post, "new_post")
                for number, text in enumerate(parts, 1):
                    db.execute("""INSERT INTO qq_outbox(event_id,part,group_openid,content,updated_at)
                        VALUES(?,?,?,?,?)""", (event_id, number, target, text.replace("TradingX 新帖", "TradingX 补发", 1), now()))
                self._add_images(db, settings, event_id, post, len(parts))
            db.execute("UPDATE qq_backfills SET full_event_id=? WHERE group_openid=? AND post_id=?",
                       (event_id, target, post["id"]))

    def enqueue(self):
        settings = load_settings(self.store.config)
        if not settings.get("enabled") or not settings.get("group_openid"):
            return
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self.store._state(db)
            if "qq_event_cursor" not in state:
                cursor = db.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
                self.store._update(db, qq_event_cursor=cursor)
                return
            rows = db.execute("SELECT * FROM events WHERE id>? ORDER BY id LIMIT 1000", (state["qq_event_cursor"],)).fetchall()
            for event in rows:
                if event["event_type"] not in settings["events"]:
                    continue
                if event["event_type"] == "video_new":
                    text = self.video_delivery.notice(db, event, settings["group_openid"])
                    if text:
                        db.execute("INSERT OR IGNORE INTO qq_outbox(event_id,part,group_openid,content,updated_at,message_type) VALUES(?,1,?,?,?,'video')",
                                   (event["id"], settings["group_openid"], text, now()))
                elif event["event_type"] in ("new_post", "updated"):
                    post = self.store.event_post(db, event)
                    if not post:
                        continue
                    parts = format_parts(post, event["event_type"])
                    for number, part in enumerate(parts, 1):
                        db.execute("INSERT OR IGNORE INTO qq_outbox(event_id,part,group_openid,content,updated_at) VALUES(?,?,?,?,?)",
                                   (event["id"], number, settings["group_openid"], part, now()))
                    self._add_images(db, settings, event["id"], post, len(parts))
            if rows:
                self.store._update(db, qq_event_cursor=rows[-1]["id"])
            self._reconcile_backfills(db, settings, state)
            if settings.get("send_video_files",False):
                for file in self.video_delivery.files(db, settings["group_openid"]):
                    video = json.loads(file["video_json"])
                    caption = f"第{video['number']}期" if video["number"] else f"视频{video['id']}"
                    caption += f" · {video['title']} · 完整MP4（{file['size']/1000000:.1f} MB）"
                    db.execute("INSERT OR IGNORE INTO qq_outbox(event_id,part,group_openid,content,updated_at,message_type,asset_key) VALUES(?,2,?,?,?,'video_file',?)",
                        (file["event_id"],settings["group_openid"],caption,now(),file["asset_key"]))

    def _add_images(self, db, settings, event_id, post, last_part):
        if not settings.get("send_images", True) or post["locked"]:
            return 0
        added = 0
        for index, image in enumerate(post["images"], 1):
            try:
                key = self.images.register(post, image, db)
            except FetchError as error:
                self.store._update(db, qq_image_error=error.code)
                continue
            if not key:
                continue
            cursor = db.execute("INSERT OR IGNORE INTO qq_outbox(event_id,part,group_openid,content,updated_at,message_type,asset_key) VALUES(?,?,?,?,?,'image',?)",
                (event_id, last_part + index, settings["group_openid"], f"TradingX #{post['id']} 配图 {index}/{len(post['images'])}", now(), key))
            added += cursor.rowcount
        return added

    def enqueue_images(self, post_id):
        settings = load_settings(self.store.config)
        if not settings.get("group_openid") or not settings.get("enabled"):
            raise QQError("group_not_bound")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT current_json FROM posts WHERE id=?", (post_id,)).fetchone()
            event = db.execute("SELECT id FROM events WHERE post_id=? ORDER BY id DESC LIMIT 1", (post_id,)).fetchone()
            if not row or not event:
                raise QQError("post_event_missing")
            last_part = db.execute("SELECT COALESCE(MAX(part),0) FROM qq_outbox WHERE event_id=? AND group_openid=?", (event[0], settings["group_openid"])).fetchone()[0]
            return self._add_images(db, settings, event[0], json.loads(row[0]), last_part)

    def deliver_one(self, api, lane="any"):
        settings = load_settings(self.store.config)
        if not settings.get("enabled") or not settings.get("group_openid"):
            return False
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # An unacknowledged part fences its own event. Never replay uncertain sends.
            # Large uploads have their own worker, but must still wait for their notice.
            lane_filter = {"any":"1", "posts":"q.message_type NOT IN ('video_file','weekly_pdf')",
                           "files":"q.message_type IN ('video_file','weekly_pdf')"}[lane]
            candidates = db.execute(f"""SELECT q.* FROM qq_outbox q
                WHERE q.status='pending' AND q.group_openid=? AND {lane_filter}
                  AND NOT EXISTS (SELECT 1 FROM qq_outbox prior WHERE prior.event_id=q.event_id
                      AND prior.group_openid=q.group_openid AND prior.part<q.part
                      AND prior.status NOT IN ('sent','cancelled'))
                ORDER BY q.id""", (settings["group_openid"],))
            waiting = False
            for row in candidates:
                asset = self.images.read(row["asset_key"]) if row["message_type"] == "image" else None
                if row["message_type"] != "image" or asset:
                    break
                waiting = True
                db.execute("""UPDATE image_assets SET status='pending',retry_at=0
                              WHERE asset_key=? AND status='ready'""", (row["asset_key"],))
            else:
                if lane != "files" and self.store._state(db).get("qq_waiting_image", False) != waiting:
                    self.store._update(db, qq_waiting_image=waiting)
                return False
            try:
                video_asset = self.video_downloads.asset(row["asset_key"]) if row["message_type"] == "video_file" else None
            except OSError:
                video_asset = None
            if row["message_type"] == "video_file" and not video_asset:
                db.execute("UPDATE qq_outbox SET status='failed',error_code='video_file_missing',updated_at=? WHERE id=?",(now(),row["id"]))
                return False
            db.execute("UPDATE qq_outbox SET status='sending',attempts=attempts+1,updated_at=? WHERE id=?", (now(), row["id"]))
        try:
            if row["message_type"] == "image":
                message_id = api.send_image(row["group_openid"], asset[2], asset[0], row["content"])
            elif row["message_type"] == "weekly_pdf":
                from .weekly import file_info
                info = file_info(self.store, row["asset_key"])
                if not info:
                    raise QQError("weekly_pdf_missing")
                name, path, checksum = info
                try:
                    message_id = api.send_pdf(row["group_openid"], name, path, row["content"],
                                              expected_sha256=checksum)
                except OSError:
                    raise QQError("weekly_read_failed") from None
            elif row["message_type"] == "video_file":
                try:
                    message_id = api.send_video(row["group_openid"],video_asset["display_name"],
                        video_asset["path"],row["content"],expected_sha256=video_asset["sha256"])
                except OSError as error:
                    # QQAPI wraps network errors. A local file read failed before the final request.
                    raise QQError("video_file_read_failed") from error
            else:
                message_id = api.send(row["group_openid"], row["content"])
        except Exception as failure:
            # No automatic replay after an ambiguous transport failure.
            error = failure if isinstance(failure, QQError) else QQError("delivery_interrupted", True)
            with self.store.connect() as db:
                db.execute("UPDATE qq_outbox SET status=?,error_code=?,updated_at=? WHERE id=?",
                           ("uncertain" if error.uncertain else "failed", error.code, now(), row["id"]))
                self.store._update(db, qq_last_error=error.code, qq_delivery_paused=False)
            return False
        with self.store.connect() as db:
            db.execute("UPDATE qq_outbox SET status='sent',message_id=?,updated_at=? WHERE id=?", (message_id, now(), row["id"]))
            if row["message_type"] == "text" and row["part"] == 1 and LOCKED_NOTICE in row["content"]:
                db.execute("""INSERT OR IGNORE INTO qq_backfills(group_openid,post_id,placeholder_id)
                    SELECT ?,post_id,? FROM events WHERE id=? AND event_type='new_post'
                    AND post_id IS NOT NULL AND json_extract(details_json,'$.locked')=1""",
                    (row["group_openid"],row["id"],row["event_id"]))
            self.store._update(db, qq_last_error=None, qq_last_test_error=None, qq_delivery_paused=False, qq_last_sent=now())
        return True

    def send_test(self, api):
        settings = load_settings(self.store.config)
        if not settings.get("group_openid"):
            raise QQError("group_not_bound")
        try:
            message_id = api.send(settings["group_openid"],
                "订阅更新提醒测试：采集与 QQ 发送服务已连接。\n数据来源：https://wall-street-skill.com/tradingx\n后续将自动发送新帖和编辑更新。")
        except QQError as error:
            with self.store.connect() as db:
                self.store._update(db, qq_last_test_error=error.code, qq_last_test_attempt=now())
            raise
        with self.store.connect() as db:
            self.store._update(db, qq_last_test=now(), qq_last_test_error=None, qq_last_test_attempt=now())
        return message_id

    def send_video_test(self, api):
        from .videos import VideoMonitor, format_video
        settings = load_settings(self.store.config)
        if not settings.get("group_openid"):
            raise QQError("group_not_bound")
        videos = VideoMonitor(self.store).listing(1)
        if not videos:
            raise QQError("video_baseline_missing")
        try:
            message_id = api.send(settings["group_openid"], format_video(videos[0], test=True))
        except QQError as error:
            with self.store.connect() as db:
                self.store._update(db, qq_last_test_error=error.code)
            raise
        with self.store.connect() as db:
            self.store._update(db, qq_video_last_test=now(), qq_last_test_error=None)
        return message_id

    def status(self, redact_target=False):
        settings = load_settings(self.store.config)
        with self.store.connect() as db:
            counts = {row[0]: row[1] for row in db.execute("SELECT status,COUNT(*) FROM qq_outbox GROUP BY status")}
            sent = {row[0]: row[1] for row in db.execute("SELECT message_type,COUNT(*) FROM qq_outbox WHERE status='sent' GROUP BY message_type")}
            file_counts = {row[0]:row[1] for row in db.execute("SELECT status,COUNT(*) FROM qq_outbox WHERE message_type='video_file' GROUP BY status")}
            file_error = db.execute("SELECT error_code FROM qq_outbox WHERE message_type='video_file' AND status IN ('failed','uncertain') ORDER BY id DESC LIMIT 1").fetchone()
            timing = db.execute("""SELECT
                MAX(CASE WHEN status='sending' THEN unixepoch('now')-unixepoch(updated_at) END) sending_age,
                MAX(CASE WHEN status='pending' THEN unixepoch('now')-unixepoch(updated_at) END) pending_age,
                MAX(CASE WHEN status='pending' AND message_type='image' THEN unixepoch('now')-unixepoch(updated_at) END) image_age
                FROM qq_outbox WHERE group_openid=?""",(settings["group_openid"],)).fetchone()
            # Extract only server-generated identifiers. Never expose text, URLs or group IDs.
            isolated = []
            if counts.get("failed") or counts.get("uncertain"):
                for item in db.execute("""SELECT q.id,e.post_id,q.message_type,q.status,q.error_code,
                           CASE WHEN q.message_type='image' THEN substr(q.content,1,96) END caption
                        FROM qq_outbox q LEFT JOIN events e ON e.id=q.event_id
                        WHERE q.status IN ('failed','uncertain') ORDER BY q.id DESC LIMIT 20"""):
                    part = dict(item)
                    caption = part.pop("caption")
                    match = re.fullmatch(r"TradingX #([0-9]+) 配图 ([0-9]+)/([0-9]+)", caption or "")
                    if match and int(match[1]) == part["post_id"]:
                        part.update(image_index=int(match[2]), image_count=int(match[3]))
                    code = part["error_code"] or ""
                    if not re.fullmatch(r"(?:[0-9]{1,10}|[a-z_]{1,40})",code):
                        part["error_code"] = "unknown"
                    isolated.append(part)
            phases = {"waiting":0,"sending":0,"delivered":0,"failed":0,"uncertain":0}
            for item in db.execute("""SELECT b.post_id,b.full_event_id,COUNT(q.id) parts,
                        sum(q.status='sent') delivered,sum(q.status='uncertain') uncertain,
                        sum(q.status IN ('failed','cancelled')) failed
                    FROM qq_backfills b LEFT JOIN qq_outbox q ON q.group_openid=b.group_openid AND q.event_id=b.full_event_id
                    WHERE b.group_openid=? GROUP BY b.post_id""",(settings["group_openid"],)):
                phase = ("waiting" if item["full_event_id"] is None else
                         "uncertain" if item["uncertain"] else
                         "failed" if item["failed"] or not item["parts"] else
                         "delivered" if item["delivered"]==item["parts"] else "sending")
                phases[phase] += 1
            remaining = db.execute("""SELECT count(*) FROM qq_backfills WHERE group_openid=?
                                      AND full_event_id IS NULL""", (settings["group_openid"],)).fetchone()[0]
            state = self.store._state(db)
        result = {"sent_weekly_pdfs": sent.get("weekly_pdf", 0),
                  "weekly_last_success": state.get("weekly_last_success"), "weekly_error": state.get("weekly_error"),
                  "isolated_details":isolated, "backfills":phases, "pending_age":timing["pending_age"],"image_age":timing["image_age"],
                  "sending_age":timing["sending_age"],"pending_unlocks": remaining, "isolated": counts.get("uncertain",0)+counts.get("failed",0),
                  "appid": settings["appid"], "target_group_name": settings["target_group_name"],
                  "target_group_number": settings["target_group_number"], "bound": bool(settings["group_openid"]),
                  "enabled": settings["enabled"], "secret_configured": (self.store.config.root / "secrets" / "qq_app_secret").exists(),
                  "outbox": counts, "sent_text": sent.get("text", 0), "sent_images": sent.get("image", 0),
                  "sent_videos": sent.get("video", 0), "video_notifications_enabled": "video_new" in settings["events"],
                  "sent_video_files":sent.get("video_file",0),"video_file_outbox":file_counts,"video_file_error":file_error[0] if file_error else None,
                  "video_last_test": state.get("qq_video_last_test"),
                  "images_enabled": settings.get("send_images", True), "waiting_image": state.get("qq_waiting_image", False),
                  "last_sent": state.get("qq_last_sent"),
                  "last_test": state.get("qq_last_test"),
                  "last_error": state.get("qq_last_error") or state.get("qq_last_test_error"),
                  "active_send_verified": bool(state.get("qq_last_test") or state.get("qq_last_sent")) and not state.get("qq_last_test_error"),
                  "connection": state.get("qq_connection", "not_started"), "last_heartbeat": state.get("qq_heartbeat")}
        if not result["bound"]:
            result["binding_command"] = self.binding_command()
        if redact_target:
            for key in ("target_group_name", "target_group_number", "binding_command"):
                result.pop(key, None)
            result["target_label"] = "机器人对话框"
            result["binding_required"] = not result["bound"]
        return result
