"""Authorized Cloudflare HLS -> local MP4, following Deal-Data's download approach.

Playback credentials are acquired from the site's normal member API, rather than
from a manually exported HAR. Signed URLs stay in private temporary playlists;
they are never command arguments, API status fields, or log messages.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import signal
import ssl
import subprocess
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import Request, build_opener, getproxies

from .client import Client, FetchError, NoRedirect, read_token, retry_after_seconds
from .config import SOURCE
from .store import encode, now


STREAM_HOST = "customer-6chy9ubzlkinqim7.cloudflarestream.com"
QQ_MAX_BYTES = 195_000_000
MAX_CAPTURE_BYTES = 1_000_000_000
# Segment cache + remux + optional transcode + 1 GiB for other services.
DOWNLOAD_FREE_BYTES = 2 * MAX_CAPTURE_BYTES + QQ_MAX_BYTES + 1024**3
HLS_DOWNLOAD_WORKERS = 12
SEGMENT_TIMEOUT = 20
SEGMENT_ATTEMPTS = 4
MAX_NETWORK_RETRIES = 5
RETRYABLE_STATUSES = frozenset((408, 429, 500, 502, 503, 504))


class VideoDownloadError(Exception):
    def __init__(self, code, retry_after=0):
        self.code = str(code)
        self.retry_after = retry_after
        super().__init__("视频任务错误（" + self.code + "）")


def network_failure(code):
    return (code in {"network_error", "stream_fetch_failed", "rate_limited"}
            or re.fullmatch(r"(?:stream_)?http_(?:408|429|5[0-9]{2})", code) is not None)


def video_filename(video):
    number = video.get("number")
    prefix = f"第{number}期" if type(number) is int and number > 0 else f"视频{video['id']}"
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(video.get("title") or "")).strip(" ._")[:55]
    return prefix + ("_" + title if title else "") + ".mp4"


def attrs(line):
    return {m[1]: m[2].strip('"') for m in re.finditer(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line.split(":", 1)[-1])}


def trusted_stream_url(url):
    try:
        p = urlsplit(url)
        host = p.hostname or ""
        valid = (p.scheme == "https" and not p.username and not p.password and p.port in (None, 443)
                 and (host == "videodelivery.net" or host.endswith(".videodelivery.net") or host.endswith(".cloudflarestream.com")))
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise VideoDownloadError("untrusted_stream_url")
    return url


def private_write(path, text):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)


def localize_playlist(text, base):
    if not text.startswith("#EXTM3U") or "#EXT-X-ENDLIST" not in text:
        raise VideoDownloadError("not_complete_vod")
    output = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-KEY"):
            if attrs(line).get("METHOD") not in ("NONE", "AES-128"):
                raise VideoDownloadError("drm_not_supported")
        if line and not line.startswith("#"):
            line = trusted_stream_url(urljoin(base, line))
        else:
            line = re.sub(r'URI="([^"]+)"', lambda m: 'URI="' + trusted_stream_url(urljoin(base, m[1])) + '"', line)
        output.append(line)
    duration = sum(float(line.split(":", 1)[1].split(",", 1)[0]) for line in output if line.startswith("#EXTINF:"))
    if duration <= 0 or duration > 4 * 3600:
        raise VideoDownloadError("invalid_video_duration")
    return "\n".join(output) + "\n", duration


def stream_manifest(url, opener=None):
    trusted_stream_url(url)
    try:
        with (opener or build_opener(NoRedirect())).open(Request(url, headers={"User-Agent": "TradingX-Local-Monitor/1.0"}), timeout=20) as response:
            data = response.read(1_000_001)
        if len(data) > 1_000_000:
            raise VideoDownloadError("manifest_too_large")
        text = data.decode("utf-8-sig")
        if not text.startswith("#EXTM3U"):
            raise VideoDownloadError("invalid_manifest")
        return text
    except HTTPError as error:
        delay = retry_after_seconds((error.headers or {}).get("Retry-After"))
        raise VideoDownloadError("stream_http_" + str(error.code), delay) from None
    except (URLError, OSError, UnicodeDecodeError, FetchError):
        raise VideoDownloadError("stream_fetch_failed") from None


def prepare_playlists(master, base, folder, duration_hint, fetch=stream_manifest):
    lines = master.splitlines()
    variants, audio = [], {}
    for index, line in enumerate(lines):
        if line.startswith("#EXT-X-MEDIA:"):
            entry = attrs(line)
            if entry.get("TYPE") == "AUDIO" and entry.get("URI"):
                group = entry.get("GROUP-ID", "")
                if group not in audio or entry.get("DEFAULT") == "YES":
                    audio[group] = (line, trusted_stream_url(urljoin(base, entry["URI"])))
        if line.startswith("#EXT-X-STREAM-INF:") and index + 1 < len(lines):
            entry = attrs(line)
            try:
                height = int(entry.get("RESOLUTION", "0x0").split("x")[-1])
                bandwidth = int(entry.get("AVERAGE-BANDWIDTH") or entry.get("BANDWIDTH", 0))
            except ValueError:
                raise VideoDownloadError("invalid_variant") from None
            variants.append((height, bandwidth, line, trusted_stream_url(urljoin(base, lines[index + 1])), entry.get("AUDIO")))
    if variants:
        candidates = [v for v in variants if v[0] <= 1080 and (not duration_hint or v[1] * duration_hint / 8 < QQ_MAX_BYTES * .9)]
        selected = max(candidates or variants, key=lambda v: (v[0], v[1])) if candidates else min(variants, key=lambda v: (v[1], v[0]))
        video_text, duration = localize_playlist(fetch(selected[3]), selected[3])
        private_write(folder / "video.m3u8", video_text)
        result = ["#EXTM3U", "#EXT-X-VERSION:6"]
        has_audio = selected[4] in audio
        if has_audio:
            audio_line, audio_url = audio[selected[4]]
            audio_text, _ = localize_playlist(fetch(audio_url), audio_url)
            private_write(folder / "audio.m3u8", audio_text)
            result.append(re.sub(r'URI="[^"]+"', 'URI="audio.m3u8"', audio_line))
        result.extend([selected[2], "video.m3u8"])
        private_write(folder / "master.m3u8", "\n".join(result) + "\n")
        return folder / "master.m3u8", duration, has_audio
    text, duration = localize_playlist(master, base)
    private_write(folder / "video.m3u8", text)
    return folder / "video.m3u8", duration, False


def _parse_byterange(spec):
    parts = str(spec).strip().split("@", 1)
    try:
        length = int(parts[0])
        offset = int(parts[1]) if len(parts) == 2 else None
    except ValueError:
        raise VideoDownloadError("invalid_byterange") from None
    if length <= 0 or (offset is not None and offset < 0):
        raise VideoDownloadError("invalid_byterange")
    return length, offset


def _segment_ext(url):
    suffix = Path(urlsplit(url).path).suffix.lower()
    return suffix if re.fullmatch(r"\.[a-z0-9]{1,8}", suffix) else ".bin"


def _sub_playlists(playlist, workspace):
    text = playlist.read_text()
    if "#EXT-X-STREAM-INF:" not in text:
        return [playlist]
    root = workspace.resolve()
    refs = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("#EXT-X-MEDIA:"):
            uri = attrs(stripped).get("URI")
            if uri:
                refs.append(uri)
        elif stripped.startswith("#EXT-X-STREAM-INF:") and index + 1 < len(lines):
            nxt = lines[index + 1].strip()
            if nxt and not nxt.startswith("#"):
                refs.append(nxt)
    found, seen = [], set()
    for ref in refs:
        candidate = (playlist.parent / ref).resolve()
        if candidate.parent != root or not candidate.is_file():
            raise VideoDownloadError("invalid_local_playlist")
        if candidate not in seen:
            seen.add(candidate)
            found.append(candidate)
    return found or [playlist]


def _https_proxy():
    raw = getproxies().get("https")
    if not raw:
        return None
    parsed = urlsplit(raw if "://" in raw else "http://" + raw)
    if parsed.scheme in ("http", "") and parsed.hostname and not parsed.username and not parsed.password:
        return parsed.hostname, parsed.port or 80
    return None


class _SegmentFetcher:
    """Thread-local HTTP/1.1 keep-alive fetcher for trusted Cloudflare HLS segments."""

    def __init__(self, timeout=SEGMENT_TIMEOUT, context=None, connection_factory=None):
        self.timeout = timeout
        self.context = context or ssl.create_default_context()
        self.connection_factory = connection_factory
        self.proxy = None if connection_factory else _https_proxy()
        self._local = threading.local()
        self._lock = threading.Lock()
        self._connections = []

    def _connect(self, host, port):
        if self.connection_factory:
            conn = self.connection_factory(host, port, self.timeout, self.context)
        elif self.proxy:
            conn = http.client.HTTPSConnection(self.proxy[0], self.proxy[1], timeout=self.timeout, context=self.context)
            conn.set_tunnel(host, port)
        else:
            conn = http.client.HTTPSConnection(host, port, timeout=self.timeout, context=self.context)
        with self._lock:
            self._connections.append(conn)
        return conn

    def _get_conn(self, key):
        pool = getattr(self._local, "conns", None)
        if pool is None:
            pool = self._local.conns = {}
        conn = pool.get(key)
        if conn is None:
            conn = self._connect(key[0], key[1])
            pool[key] = conn
        return conn

    def _drop_conn(self, key):
        pool = getattr(self._local, "conns", None)
        if not pool:
            return
        conn = pool.pop(key, None)
        if conn is not None:
            with self._lock:
                try:
                    self._connections.remove(conn)
                except ValueError:
                    pass
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        with self._lock:
            conns, self._connections = self._connections, []
        for conn in conns:
            try:
                conn.close()
            except OSError:
                pass

    def download(self, url, dest, byte_range, stopped, reserve_bytes, release_bytes):
        trusted_stream_url(url)
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port or 443
        target = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
        key = (host, port)
        headers = {
            "User-Agent": "TradingX-Local-Monitor/1.0",
            "Connection": "keep-alive",
            "Accept-Encoding": "identity",
        }
        expected_range_len = None
        if byte_range is not None:
            start, end = byte_range
            expected_range_len = end - start + 1
            headers["Range"] = f"bytes={start}-{end}"

        last_error = VideoDownloadError("stream_fetch_failed")
        for attempt in range(1, SEGMENT_ATTEMPTS + 1):
            if stopped.is_set():
                raise VideoDownloadError("interrupted")
            written = 0
            try:
                conn = self._get_conn(key)
                conn.request("GET", target, headers=headers)
                response = conn.getresponse()
                status = response.status
                if 300 <= status < 400:
                    self._drop_conn(key)
                    raise VideoDownloadError("stream_redirect_blocked")
                if status in RETRYABLE_STATUSES:
                    delay = retry_after_seconds(response.getheader("Retry-After"))
                    self._drop_conn(key)
                    last_error = VideoDownloadError("stream_http_" + str(status), delay)
                    # Long delays belong to the persistent queue, not a worker.
                    if attempt < SEGMENT_ATTEMPTS and delay <= 5:
                        stopped.wait(delay or (0.3 * attempt))
                        continue
                    raise last_error
                if byte_range is not None and status not in (200, 206):
                    self._drop_conn(key)
                    raise VideoDownloadError("stream_http_" + str(status))
                if byte_range is None and status != 200:
                    self._drop_conn(key)
                    raise VideoDownloadError("stream_http_" + str(status))

                content_length_raw = response.getheader("Content-Length")
                content_length = None
                if content_length_raw is not None and not response.getheader("Transfer-Encoding"):
                    try:
                        content_length = int(content_length_raw)
                    except ValueError:
                        content_length = None
                if content_length is not None and content_length < 0:
                    self._drop_conn(key)
                    raise VideoDownloadError("invalid_segment_length")

                slice_start = byte_range[0] if (byte_range is not None and status == 200) else 0
                slice_remaining = expected_range_len if (byte_range is not None and status == 200) else None
                skipped = 0
                raw_read = 0
                descriptor = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, "wb") as handle:
                    while True:
                        if stopped.is_set():
                            self._drop_conn(key)
                            raise VideoDownloadError("interrupted")
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        raw_read += len(chunk)
                        if slice_remaining is not None:
                            if skipped < slice_start:
                                drop = min(len(chunk), slice_start - skipped)
                                skipped += drop
                                chunk = chunk[drop:]
                                if not chunk:
                                    continue
                            if len(chunk) > slice_remaining:
                                chunk = chunk[:slice_remaining]
                            slice_remaining -= len(chunk)
                        if chunk:
                            reserve_bytes(len(chunk))
                            written += len(chunk)
                            handle.write(chunk)
                        if slice_remaining == 0:
                            # Close connection rather than draining an unwanted full body on 200.
                            self._drop_conn(key)
                            break

                if (response.getheader("Connection") or "").lower() == "close":
                    self._drop_conn(key)
                if slice_remaining is None and content_length is not None and raw_read != content_length:
                    raise http.client.IncompleteRead(b"", max(0, content_length - raw_read))
                if expected_range_len is not None and written != expected_range_len:
                    raise http.client.IncompleteRead(b"", max(0, expected_range_len - written))
                return written
            except VideoDownloadError as error:
                if written:
                    release_bytes(written)
                if dest.exists():
                    try:
                        dest.unlink()
                    except OSError:
                        pass
                raise error
            except (http.client.HTTPException, OSError, TimeoutError):
                self._drop_conn(key)
                if written:
                    release_bytes(written)
                if dest.exists():
                    try:
                        dest.unlink()
                    except OSError:
                        pass
                last_error = VideoDownloadError("stream_fetch_failed")
                if attempt < SEGMENT_ATTEMPTS:
                    stopped.wait(0.3 * attempt)
                    continue
                raise last_error
        raise last_error


def download_hls_segments(
    playlist,
    workspace,
    workers=HLS_DOWNLOAD_WORKERS,
    max_bytes=MAX_CAPTURE_BYTES,
    stopped=None,
    on_progress=None,
    fetcher=None,
):
    """Download every HLS segment/init/key referenced by local playlists concurrently,
    then rewrite playlists to local relative paths so ffmpeg muxes purely from disk.
    """
    stop_event = stopped or threading.Event()
    media_playlists = _sub_playlists(playlist, workspace)
    seg_dir = workspace / "segments"
    seg_dir.mkdir(mode=0o700, exist_ok=True)
    seg_dir.chmod(0o700)

    tasks = []
    task_map = {}
    rewritten = []

    def register(url, byte_range=None):
        trusted_stream_url(url)
        key = (url, byte_range)
        local_rel = task_map.get(key)
        if local_rel is None:
            name = f"{len(tasks):05d}{_segment_ext(url)}"
            local_rel = f"segments/{name}"
            task_map[key] = local_rel
            tasks.append((url, byte_range, seg_dir / name))
        return local_rel

    for media_path in media_playlists:
        lines = media_path.read_text().splitlines()
        out_lines = []
        pending_br = None
        last_end_by_url = {}
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#EXT-X-BYTERANGE:"):
                pending_br = _parse_byterange(stripped.split(":", 1)[1])
                continue
            if stripped.startswith("#EXT-X-MAP:"):
                entry = attrs(stripped)
                uri = entry.get("URI")
                if uri:
                    byte_range = None
                    if "BYTERANGE" in entry:
                        length, offset = _parse_byterange(entry["BYTERANGE"])
                        start = offset or 0
                        byte_range = (start, start + length - 1)
                    local_rel = register(uri, byte_range)
                    updated = re.sub(r'URI="[^"]+"', f'URI="{local_rel}"', stripped, count=1)
                    if "BYTERANGE" in entry:
                        updated = re.sub(r',?\s*BYTERANGE="[^"]*"', "", updated)
                        updated = re.sub(r"^#EXT-X-MAP:,", "#EXT-X-MAP:", updated)
                    out_lines.append(updated)
                else:
                    out_lines.append(stripped)
                continue
            if stripped.startswith("#EXT-X-KEY:"):
                entry = attrs(stripped)
                if entry.get("METHOD") not in (None, "NONE", "AES-128"):
                    raise VideoDownloadError("drm_not_supported")
                uri = entry.get("URI")
                if uri and entry.get("METHOD") != "NONE":
                    local_rel = register(uri, None)
                    out_lines.append(re.sub(r'URI="[^"]+"', f'URI="{local_rel}"', stripped, count=1))
                else:
                    out_lines.append(stripped)
                continue
            if stripped.startswith("#"):
                out_lines.append(stripped)
                continue
            byte_range = None
            if pending_br is not None:
                length, offset = pending_br
                pending_br = None
                start = offset if offset is not None else last_end_by_url.get(stripped, -1) + 1
                end = start + length - 1
                last_end_by_url[stripped] = end
                byte_range = (start, end)
            out_lines.append(register(stripped, byte_range))
        rewritten.append((media_path, "\n".join(out_lines) + "\n"))

    if not tasks:
        return 0

    abort = threading.Event()
    bytes_lock = threading.Lock()
    total_bytes = [0]

    def is_aborted():
        return stop_event.is_set() or abort.is_set()

    class _AbortProxy:
        def is_set(self):
            return is_aborted()

        def wait(self, timeout):
            deadline = time.monotonic() + max(0.0, timeout)
            while not is_aborted():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                stop_event.wait(min(0.1, remaining))
            return True

    def reserve_bytes(delta):
        with bytes_lock:
            if total_bytes[0] + delta > max_bytes:
                abort.set()
                raise VideoDownloadError("video_capture_too_large")
            total_bytes[0] += delta

    def release_bytes(delta):
        with bytes_lock:
            total_bytes[0] = max(0, total_bytes[0] - delta)

    owns_fetcher = fetcher is None
    active_fetcher = fetcher or _SegmentFetcher()
    abort_proxy = _AbortProxy()
    first_error = None
    completed = 0
    total = len(tasks)
    last_report = 0.0

    try:
        max_workers = max(1, min(int(workers), total))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [
                pool.submit(active_fetcher.download, url, dest, br, abort_proxy, reserve_bytes, release_bytes)
                for url, br, dest in tasks
            ]
            for future in as_completed(futures):
                try:
                    future.result()
                except VideoDownloadError as error:
                    if first_error is None or (first_error.code == "interrupted" and error.code != "interrupted"):
                        first_error = error
                    abort.set()
                except Exception:
                    if first_error is None or first_error.code == "interrupted":
                        first_error = VideoDownloadError("stream_fetch_failed")
                    abort.set()
                else:
                    completed += 1
                    now_mono = time.monotonic()
                    if on_progress and (completed == total or now_mono - last_report >= 2.0):
                        on_progress(completed / total)
                        last_report = now_mono
    finally:
        if owns_fetcher:
            active_fetcher.close()

    if stop_event.is_set():
        raise VideoDownloadError("interrupted")
    if first_error is not None:
        raise first_error

    for media_path, content in rewritten:
        private_write(media_path, content)
    return total_bytes[0]


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def probe_video(path):
    probe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    try:
        result = subprocess.run([probe, "-v", "error", "-protocol_whitelist", "file", "-show_format", "-show_streams", "-of", "json", str(path)],
                                capture_output=True, timeout=30, check=True)
        data = json.loads(result.stdout)
        videos = [s for s in data["streams"] if s.get("codec_type") == "video"]
        if not videos:
            raise ValueError()
        return {"duration": float(data["format"]["duration"]), "width": int(videos[0]["width"]),
                "height": int(videos[0]["height"]), "audio": any(s.get("codec_type") == "audio" for s in data["streams"])}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        raise VideoDownloadError("invalid_downloaded_video") from None


class VideoDownloads:
    def __init__(self, store):
        self.store, self.config = store, store.config
        self.folder = self.config.root / "data" / "videos"
        self.folder.mkdir(mode=0o700, exist_ok=True);self.folder.chmod(0o700)
        self.stopped = threading.Event()
        self.process = None
        self._progress_floor = 0.0
        with store.connect() as db:
            db.executescript("""CREATE TABLE IF NOT EXISTS video_download_jobs(
                id INTEGER PRIMARY KEY AUTOINCREMENT,event_id INTEGER UNIQUE NOT NULL,video_id INTEGER NOT NULL,
                video_json TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',asset_key TEXT,error_code TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,retry_at REAL NOT NULL DEFAULT 0,progress REAL NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,network_failures INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS video_files(asset_key TEXT PRIMARY KEY,video_id INTEGER NOT NULL,
                filename TEXT NOT NULL,size INTEGER NOT NULL,sha256 TEXT NOT NULL,duration REAL NOT NULL,
                width INTEGER NOT NULL,height INTEGER NOT NULL,has_audio INTEGER NOT NULL,created_at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS video_jobs_by_video ON video_download_jobs(video_id);
            """)
            # Several workers can start together on an existing database.
            column = "SELECT 1 FROM pragma_table_info('video_download_jobs') WHERE name='network_failures'"
            if not db.execute(column).fetchone():
                db.execute("BEGIN IMMEDIATE")
                if not db.execute(column).fetchone():
                    db.execute("ALTER TABLE video_download_jobs ADD COLUMN network_failures INTEGER NOT NULL DEFAULT 0")

    def recover(self):
        """Retire only legacy metadata work, retaining job and send history."""
        with self.store.connect() as db:
            db.execute("""UPDATE video_download_jobs
                          SET status='cancelled', error_code='metadata_only', retry_at=0, updated_at=?
                          WHERE status IN ('pending','failed','downloading')
                            AND event_id IN (SELECT id FROM events WHERE event_type='video_updated')""", (now(),))
            db.execute("UPDATE video_download_jobs SET status='pending',error_code='worker_interrupted',retry_at=0 WHERE status='downloading'")

    def enabled(self):
        from .qq_push import QQError, load_settings
        from .telegram_push import videos_enabled
        if (self.config.root / "qq_bot.json").exists():
            try:
                if load_settings(self.config).get("send_video_files", False): return True
            except (QQError, OSError, ValueError):
                pass
        return videos_enabled(self.config)

    def request(self, video_id):
        from .videos import VideoMonitor
        if not self.enabled():
            raise VideoDownloadError("video_download_disabled")
        videos = [v for v in VideoMonitor(self.store).listing(10000) if v["id"] == video_id]
        if not videos:
            raise VideoDownloadError("video_not_found")
        with self.store.connect() as db:
            state = self.store._state(db)
            if "video_download_cursor" not in state:
                self.store._update(db, video_download_cursor=db.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0])
            self.store._event(db, now(), "video_download_requested", video=videos[0])
        self.enqueue()

    def enqueue(self):
        if not self.enabled():return
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self.store._state(db)
            if "video_download_cursor" not in state:
                self.store._update(db, video_download_cursor=db.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]);return
            events = db.execute("SELECT * FROM events WHERE id>? ORDER BY id LIMIT 1000", (state["video_download_cursor"],)).fetchall()
            for event in events:
                kind = event["event_type"]
                if kind not in ("video_new", "video_stream_ready", "video_download_requested"):
                    continue
                video = json.loads(event["details_json"])["video"]
                manual = kind == "video_download_requested"
                if not manual and not video.get("has_stream", True):
                    continue
                # An automatic release gets one job per video. A manual retry
                # can reopen an exhausted download but must not fork a live job.
                prior = db.execute("""SELECT status FROM video_download_jobs
                                      WHERE video_id=? AND status!='cancelled'""", (video["id"],)).fetchall()
                if prior and (not manual or any(r["status"] in ("pending", "downloading", "failed") for r in prior)):
                    continue
                db.execute("INSERT OR IGNORE INTO video_download_jobs(event_id,video_id,video_json,updated_at) VALUES(?,?,?,?)",
                           (event["id"], video["id"], encode(video), now()))
            if events:self.store._update(db, video_download_cursor=events[-1]["id"])

    def asset(self, key):
        if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):return None
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM video_files WHERE asset_key=?", (key,)).fetchone()
            job = db.execute("SELECT video_json FROM video_download_jobs WHERE asset_key=? ORDER BY id DESC LIMIT 1", (key,)).fetchone()
        if not row:return None
        result = dict(row)
        if result["filename"] != key + ".mp4":return None
        path = self.folder / result["filename"]
        if not path.is_file() or path.stat().st_size != result["size"]:return None
        video = json.loads(job[0]) if job else {"id":result["video_id"]}
        result.update(number=video.get("number"), title=video.get("title"), display_name=video_filename(video))
        result["path"] = path
        return result

    def _progress(self, job_id, value):
        with self.store.connect() as db:
            db.execute("UPDATE video_download_jobs SET progress=?,updated_at=? WHERE id=?", (min(99, value), now(), job_id))
            self.store._update(db, video_download_heartbeat=now())

    def _ffmpeg(self, arguments, job_id, duration, output):
        ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
        command = [ffmpeg, "-nostdin", "-y", "-loglevel", "error", "-nostats", "-progress", "pipe:1"] + arguments + [str(output)]
        try:
            self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            last_update = 0
            for line in self.process.stdout:
                if self.stopped.is_set():self.process.terminate()
                if time.monotonic() - last_update >= 5 and line.startswith("out_time_us="):
                    try:
                        ratio = max(0.0, min(1.0, int(line.strip().split("=", 1)[1]) / 1_000_000 / duration))
                        self._progress(job_id, self._progress_floor + (99.0 - self._progress_floor) * ratio)
                    except ValueError:pass
                    last_update = time.monotonic()
                if output.exists() and output.stat().st_size > MAX_CAPTURE_BYTES:
                    self.process.terminate();raise VideoDownloadError("video_capture_too_large")
            if self.process.wait() != 0:raise VideoDownloadError("ffmpeg_failed")
            if self.stopped.is_set():raise VideoDownloadError("interrupted")
        except OSError:
            raise VideoDownloadError("ffmpeg_unavailable") from None
        finally:
            if self.process and self.process.poll() is None:
                self.process.terminate()
                try:self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:self.process.kill();self.process.wait()
            self.process = None

    def download_one(self):
        if not self.enabled():return False
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM video_download_jobs WHERE status IN ('pending','failed') AND retry_at<=? ORDER BY id LIMIT 1", (time.time(),)).fetchone()
            if not row:return False
            if shutil.disk_usage(self.folder).free < DOWNLOAD_FREE_BYTES:
                db.execute("""UPDATE video_download_jobs SET status='pending',error_code='low_disk',
                              retry_at=?,updated_at=? WHERE id=?""", (time.time()+300, now(), row["id"]))
                return False
            started = time.monotonic()
            job = dict(row)
            db.execute("UPDATE video_download_jobs SET status='downloading',attempts=attempts+1,error_code=NULL,progress=0,updated_at=? WHERE id=?", (now(), job["id"]))
        retry_after = 0
        workspace = self.folder / (".job-" + str(job["id"]))
        try:
            shutil.rmtree(workspace, ignore_errors=True);workspace.mkdir(mode=0o700)
            playback = Client(self.config)._get(SOURCE + "/api/video-stream?episode=" + str(job["video_id"]), read_token(self.config))
            token, stream_id = playback.get("signedToken"), playback.get("cfStreamId")
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{20,16384}", token) or not isinstance(stream_id, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", stream_id):
                raise VideoDownloadError("playback_not_authorized")
            key = hashlib.sha256((str(job["video_id"]) + ":" + stream_id).encode()).hexdigest()
            asset = self.asset(key)
            video = json.loads(job["video_json"])
            if not asset:
                # Same signed playback endpoint as the provided Deal-Data custom-domain fallback.
                url = "https://" + STREAM_HOST + "/" + quote(token, safe="") + "/manifest/video.m3u8"
                master = stream_manifest(url)
                hint = 0
                try:
                    for part in video["duration"].split(":"):hint = hint * 60 + int(part)
                except (ValueError, KeyError):hint = 0
                playlist, duration, needs_audio = prepare_playlists(master, url, workspace, hint)
                local_only = False
                if playlist.is_file():
                    download_hls_segments(
                        playlist,
                        workspace,
                        stopped=self.stopped,
                        on_progress=lambda ratio: self._progress(job["id"], ratio * 95.0),
                    )
                    local_only = True
                output = workspace / "capture.mp4"
                whitelist = "file,crypto" if local_only else "file,https,tls,tcp,crypto"
                self._progress_floor = 95.0 if local_only else 0.0
                try:
                    self._ffmpeg(["-protocol_whitelist", whitelist, "-allowed_extensions", "ALL", "-i", str(playlist),
                                  "-c", "copy", "-movflags", "+faststart"], job["id"], duration, output)
                finally:
                    self._progress_floor = 0.0
                info = probe_video(output)
                if abs(info["duration"] - duration) > max(3, duration * .02) or (needs_audio and not info["audio"]):
                    raise VideoDownloadError("incomplete_video")
                if output.stat().st_size > QQ_MAX_BYTES:
                    target_bitrate = int(QQ_MAX_BYTES * .9 * 8 / duration) - 96000
                    if target_bitrate < 150000:raise VideoDownloadError("video_too_large_for_qq")
                    smaller = workspace / "share.mp4"
                    self._ffmpeg(["-i", str(output), "-c:v", "libx264", "-preset", "fast", "-b:v", str(target_bitrate),
                        "-maxrate", str(target_bitrate), "-bufsize", str(target_bitrate * 2), "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart"], job["id"], duration, smaller)
                    output = smaller;info = probe_video(output)
                size = output.stat().st_size
                if size > QQ_MAX_BYTES:raise VideoDownloadError("video_too_large_for_qq")
                checksum = sha256_file(output);filename = key + ".mp4"
                os.replace(output, self.folder / filename);(self.folder / filename).chmod(0o600)
                with self.store.connect() as db:
                    db.execute("INSERT OR REPLACE INTO video_files VALUES(?,?,?,?,?,?,?,?,?,?)", (key, job["video_id"], filename, size, checksum,
                        info["duration"], info["width"], info["height"], int(info["audio"]), now()))
            with self.store.connect() as db:
                db.execute("UPDATE video_download_jobs SET status='ready',asset_key=?,error_code=NULL,retry_at=0,progress=100,updated_at=? WHERE id=?", (key, now(), job["id"]))
                self.store._event(db, now(), "video_file_ready", video=video, asset_key=key)
            self.store.record_elapsed(job["video_id"], "download", started)
            return True
        except (FetchError, VideoDownloadError) as error:
            code = error.code
            retry_after = error.retry_after
        except Exception:
            code = "video_download_failed"
        finally:
            shutil.rmtree(workspace, ignore_errors=True)
        # Network failures have their own persistent budget. In particular,
        # authorization and shutdown failures do not spend a network retry.
        failures = job["network_failures"]
        if network_failure(code):
            backoff = failures
            failures += 1
        else:
            retry_after = 0
            backoff = job["attempts"]
        exhausted = failures > MAX_NETWORK_RETRIES
        delay = max(retry_after, min(3600, 120 * 2 ** min(backoff, 5)))
        with self.store.connect() as db:
            db.execute("""UPDATE video_download_jobs SET status=?,error_code=?,retry_at=?,network_failures=?,
                          updated_at=? WHERE id=?""",
                       ("exhausted" if exhausted else "failed", code, 0 if exhausted else time.time() + delay,
                        failures, now(), job["id"]))
        return False

    def status(self):
        with self.store.connect() as db:
            counts = {r[0]:r[1] for r in db.execute("SELECT status,COUNT(*) FROM video_download_jobs GROUP BY status")}
            records = db.execute("SELECT * FROM video_files ORDER BY created_at DESC,video_id DESC").fetchall()
            latest = db.execute("""SELECT id,video_id,status,progress,error_code,attempts,network_failures,retry_at,updated_at
                                 FROM video_download_jobs WHERE status!='cancelled' ORDER BY id DESC LIMIT 1""").fetchone()
            state = self.store._state(db)
            summary = {}
            if db.execute("SELECT 1 FROM pragma_table_info('video_summary_jobs') WHERE name='phase'").fetchone():
                row = db.execute("""SELECT j.status,j.phase,j.updated_at,j.retry_at,f.video_id,j.attempts,
                                  CASE WHEN j.phase='transcription' THEN
                                   (SELECT round(100.0*sum(end_frame-start_frame)/max(total_frames),1)
                                    FROM asr_windows WHERE asset_key=j.asset_key) END AS percent
                                  FROM video_summary_jobs j JOIN video_files f USING(asset_key)
                                  ORDER BY (j.status in ('pending','ready','sending')) DESC, j.updated_at DESC,j.rowid DESC LIMIT 1""").fetchone()
                summary = dict(row) if row else {}
                summary["counts"] = dict(db.execute("SELECT status,count(*) FROM video_summary_jobs GROUP BY status"))
            disk_paused = db.execute("SELECT 1 FROM video_download_jobs WHERE status='pending' AND error_code='low_disk' LIMIT 1").fetchone()
            timing = db.execute("""SELECT video_id,stage,elapsed_ms FROM video_timings
                                   WHERE video_id=(SELECT video_id FROM video_timings ORDER BY updated_at DESC LIMIT 1)""").fetchall()
        files, size, latest_file = 0, 0, None
        missing, archived = [], []
        for row in records:
            name = row["filename"]
            if name != row["asset_key"]+".mp4" or not re.fullmatch(r"[a-f0-9]{64}[.]mp4", name):
                missing.append(row["video_id"])
                continue
            path = self.folder / name
            try:
                if not path.is_file() or path.stat().st_size != row["size"]:
                    archive = self.folder / "archive" / name
                    kept = archive.is_file() and archive.stat().st_size == row["size"]
                    marker = archive.with_suffix(".mp4.json")
                    if not kept and marker.is_file() and marker.stat().st_size < 2048:
                        try:
                            record = json.loads(marker.read_text())
                            kept = isinstance(record,dict) and record.get("sha256")==row["sha256"] and record.get("size")==row["size"]
                        except (ValueError,UnicodeError):
                            pass
                    (archived if kept else missing).append(row["video_id"])
                    continue
            except OSError:
                missing.append(row["video_id"])
                continue
            files += 1
            size += row["size"]
            if latest_file is None:
                asset = self.asset(row["asset_key"])
                if asset:
                    latest_file = {k:asset[k] for k in ("asset_key","video_id","size","duration","width","height",
                                                        "has_audio","created_at","number","title","display_name")}
                    latest_file["local_url"] = "/api/video-files/"+row["asset_key"]
        return {"enabled": self.enabled(), "jobs": counts, "downloaded_files":files, "bytes":size,
                "summary":summary, "recorded_files":len(records), "missing_ids":missing, "archived_ids":archived,
                "timing_video_id":timing[0][0] if timing else None,
                "stage_ms":{row["stage"]:row["elapsed_ms"] for row in timing},
                "disk_paused":bool(disk_paused),
                "latest_job":dict(latest) if latest else None,"latest_file":latest_file,
                "worker_heartbeat":state.get("video_download_heartbeat"),"qq_max_bytes":QQ_MAX_BYTES}


def run_downloads(config):
    from .runner import lock
    from .store import Store
    store = Store(config);downloads = VideoDownloads(store)
    def stop(*_):
        downloads.stopped.set()
        if downloads.process and downloads.process.poll() is None:downloads.process.terminate()
    for signum in (signal.SIGINT, signal.SIGTERM):signal.signal(signum, stop)
    with lock(config, "video_download_worker.lock"):
        downloads.recover()
        while not downloads.stopped.is_set():
            with store.connect() as db:store._update(db, video_download_heartbeat=now())
            try:
                downloads.enqueue();downloads.download_one()
            except Exception:
                with store.connect() as db:store._update(db, video_download_worker_error="worker_error")
            downloads.stopped.wait(5)
