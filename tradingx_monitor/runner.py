from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import fcntl
import logging
from logging.handlers import RotatingFileHandler
import os
import random
import signal
import threading
import time

from .client import Client, FetchError
from .store import now


LOG = logging.getLogger("tradingx")


def setup_logging(config):
    handler = RotatingFileHandler(config.root / "logs" / "monitor.log", maxBytes=2_000_000,
                                  backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.setLevel(logging.INFO)
    LOG.handlers.clear()
    LOG.addHandler(handler)
    LOG.addHandler(logging.StreamHandler())


@contextmanager
def lock(config, name):
    with (config.root / "data" / name).open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise FetchError("already_running", "已有进程正在执行此操作，请勿重复启动") from None
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def collect(config, store, client=None, *, scheduled=False):
    started = now()
    try:
        with lock(config, "poll.lock"):
            opts = {}
            if scheduled:
                with store.connect() as db:
                    state = store._state(db)
                    stamp = state.get("last_full_poll")
                    if stamp and 0 <= time.time() - datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() < 3600:
                        opts = dict(anchors={row[0] for row in db.execute("SELECT id FROM posts ORDER BY id DESC LIMIT 100")},
                                    previous_viewer=state.get("viewer"))
            snapshot = (client or Client(config)).fetch(**opts)
            snapshot["reconcile_history"] = scheduled and not snapshot.get("incremental")
            result = store.success(snapshot, started)
            from .images import ImageArchive
            result["images"] = ImageArchive(store).sync(snapshot["posts"], verify=not snapshot.get("incremental"))
        LOG.info("poll_ok posts=%s new=%s changed=%s viewer=%s baseline=%s",
                 result["posts"], result["new"], result["changed"], result["viewer"], result["baseline"])
        return result, None
    except FetchError as error:
        # A simultaneous manual 'once' must not mark the active daemon as failed.
        if error.code != "already_running":
            store.failure(error, started)
        LOG.warning("poll_failed code=%s message=%s", error.code, str(error))
        return None, error


def next_delay(config, failures, error=None):
    if failures:
        # One early retry for a transient read. Never accelerate rate limits
        # or replay a delivery. Subsequent failures use the usual backoff.
        if failures == 1 and error and error.code in ("network_error","http_408","http_500","http_502","http_503","http_504"):
            return max(60, error.retry_after)
        delay = min(config.max_backoff_seconds, config.interval_seconds * 2 ** min(failures, 12))
        return max(delay, error.retry_after if error else 0)
    return max(60, config.interval_seconds * random.uniform(1 - config.jitter_ratio, 1 + config.jitter_ratio))


def poll_videos(videos, stopped):
    # This schedule is independent of pagination and image downloads.
    while not stopped.is_set():
        try:
            due = videos.status().get("next_check") or time.time()
            if stopped.wait(max(0, due-time.time())):
                return
            _, error = videos.poll()
            if error:
                LOG.warning("video_poll_failed code=%s",error.code)
            if stopped.wait(1):
                return
        except Exception:
            LOG.error("video_poll_failed code=internal_error")
            if stopped.wait(15):
                return


def run(config, store, no_dashboard=False):
    from .web import make_server
    from .videos import VideoMonitor
    stopped = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stopped.set())
    with lock(config, "run.lock"):
        server = video_thread = None
        try:
            videos = VideoMonitor(store)
            if not no_dashboard:
                server = make_server(config, store)
                threading.Thread(target=server.serve_forever, daemon=True).start()
                LOG.info("dashboard http://127.0.0.1:%s", config.port)
            post_config = replace(config, interval_seconds=config.post_interval_seconds or config.interval_seconds)
            next_post = time.time()
            pending = store.status().get("next_poll_at")
            if pending:
                try:
                    wait_until = datetime.fromisoformat(pending.replace("Z", "+00:00"))
                    next_post = wait_until.timestamp()
                except (ValueError, TypeError):
                    pass
            video_thread = threading.Thread(target=poll_videos, args=(videos,stopped),
                                            name="video-catalogue",daemon=True)
            video_thread.start()
            while not stopped.is_set():
                if time.time() >= next_post:
                    try:
                        _, error = collect(config, store, scheduled=True)
                    except Exception:
                        # Never include arbitrary exception strings or remote bodies in logs.
                        error = FetchError("internal_error", "内部错误，请检查磁盘空间、数据库和程序版本")
                        store.failure(error, now())
                        LOG.error("poll_failed code=internal_error")
                    failures = store.status().get("consecutive_failures", 0)
                    next_post = time.time() + next_delay(post_config, failures, error)
                    store.schedule(datetime.fromtimestamp(next_post, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"))
                stopped.wait(max(0, next_post-time.time()))
        finally:
            stopped.set()
            if video_thread:
                video_thread.join(timeout=config.request_timeout+2)
            if server:
                server.shutdown()
                server.server_close()
            store.schedule(None)
            LOG.info("monitor_stopped")
