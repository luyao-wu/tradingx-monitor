from contextlib import contextmanager
from datetime import datetime, timezone
import json
import sqlite3
import time


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# More than five historical changes in a single successful poll are archived
# together. New publications and manual operations have independent paths.
BATCH_THRESHOLD = 6


def changed(previous, current):
    """Only comparable, visible content can establish an edit."""
    if previous["locked"] or current["locked"]:
        return False

    def content(post):
        text = " ".join(post["text"].split())
        images = sorted(image.get("id", "") for image in post["images"])
        return text, images

    return content(previous) != content(current)


def historical_batch(db, items, *, videos=False):
    """Identify backfilled IDs in a burst, keeping genuinely later releases."""
    if len(items) < BATCH_THRESHOLD:
        return set()
    query = ("SELECT COUNT(*),MAX(julianday(json_extract(current_json, '$.created_at'))) FROM videos"
             if videos else "SELECT COUNT(*),MAX(julianday(json_extract(current_json, '$.createdAt'))) FROM posts")
    count, newest = db.execute(query).fetchone()
    if not count:
        return set()
    if newest is None:
        return {item["id"] for item in items}
    field = "created_at" if videos else "createdAt"
    return {item["id"] for item in items
            if not db.execute("SELECT julianday(?) > ?", (item.get(field), newest)).fetchone()[0]}


class Store:
    def __init__(self, config):
        self.config = config
        config.prepare()
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS posts (
                    id INTEGER PRIMARY KEY, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
                    current_json TEXT NOT NULL, full_json TEXT, full_seen TEXT
                );
                CREATE TABLE IF NOT EXISTS revisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, post_id INTEGER NOT NULL,
                    observed_at TEXT NOT NULL, kind TEXT NOT NULL, payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL,
                    event_type TEXT NOT NULL, post_id INTEGER, details_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS polls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL, ok INTEGER NOT NULL, post_count INTEGER,
                    new_count INTEGER, changed_count INTEGER, error_code TEXT
                );
                CREATE TABLE IF NOT EXISTS video_timings (
                    video_id INTEGER NOT NULL, stage TEXT NOT NULL, elapsed_ms INTEGER NOT NULL,
                    updated_at TEXT NOT NULL, PRIMARY KEY(video_id,stage));
                CREATE TABLE IF NOT EXISTS asr_windows (
                    asset_key TEXT NOT NULL, signature TEXT NOT NULL, start_frame INTEGER NOT NULL,
                    end_frame INTEGER NOT NULL, total_frames INTEGER NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(asset_key,start_frame));
                CREATE INDEX IF NOT EXISTS revisions_post ON revisions(post_id, id);
            """)
        config.database.chmod(0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.config.database, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _state(db):
        return {r["key"]: json.loads(r["value"]) for r in db.execute("SELECT key, value FROM state")}

    @staticmethod
    def _update(db, **values):
        db.executemany("INSERT INTO state VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       [(k, encode(v)) for k, v in values.items()])

    @staticmethod
    def _event(db, when, kind, post_id=None, **details):
        db.execute("INSERT INTO events(observed_at,event_type,post_id,details_json) VALUES(?,?,?,?)",
                   (when, kind, post_id, encode(details)))

    @staticmethod
    def _trim_polls(db):
        db.execute("DELETE FROM polls WHERE id <= (SELECT COALESCE(MAX(id),0)-1000 FROM polls)")

    def record_elapsed(self, video_id, stage, started):
        # A metrics write must never change the outcome of a delivery.
        elapsed = max(0, round((time.monotonic() - started) * 1000))
        try:
            with self.connect() as db:
                db.execute("INSERT OR REPLACE INTO video_timings VALUES (?,?,?,?)",
                           (video_id, stage, elapsed, now()))
        except sqlite3.Error:
            pass

    def success(self, snapshot, started_at):
        when, new_count, changed_count = now(), 0, 0
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old_state = self._state(db)
            baseline = not old_state.get("initialized", False)
            posts = sorted(snapshot["posts"], key=lambda p: p["id"])
            incremental = snapshot.get("incremental", False)
            pending = []
            backfill = set()
            if not baseline and len(posts) >= BATCH_THRESHOLD:
                known = {row[0] for row in db.execute(
                    "SELECT id FROM posts WHERE id IN (SELECT value FROM json_each(?))",
                    (encode([p["id"] for p in posts]),))}
                backfill = historical_batch(db, [p for p in posts if p["id"] not in known])
            if snapshot.get("reconcile_history") and not baseline:
                # Extending the page limit must not broadcast previously unseen old posts.
                high = db.execute("SELECT COALESCE(MAX(id),0) FROM posts").fetchone()[0]
                backfill.update(p["id"] for p in posts if p["id"] <= high)
            for post in posts:
                row = db.execute("SELECT current_json FROM posts WHERE id=?", (post["id"],)).fetchone()
                payload = encode(post)
                full = None if post["locked"] else payload
                kind = None
                if row is None:
                    db.execute("INSERT INTO posts VALUES(?,?,?,?,?,?)",
                               (post["id"], when, when, payload, full, when if full else None))
                    kind = "baseline" if baseline else "new_post"
                    if not baseline and post["id"] not in backfill:
                        new_count += 1
                else:
                    previous = json.loads(row["current_json"])
                    if previous["locked"] and not post["locked"]:
                        kind = "unlocked"
                    elif changed(previous, post):
                        kind = "updated"
                    db.execute("UPDATE posts SET last_seen=?,current_json=?,full_json=COALESCE(?,full_json),"
                               "full_seen=CASE WHEN ? IS NOT NULL THEN ? ELSE full_seen END WHERE id=?",
                               (when, payload, full, full, when, post["id"]))
                    if kind:
                        changed_count += 1
                if kind:
                    revision_id = db.execute(
                        "INSERT INTO revisions(post_id,observed_at,kind,payload_json) VALUES(?,?,?,?)",
                        (post["id"], when, kind, payload)).lastrowid
                    if kind != "baseline":
                        pending.append((kind, post, revision_id))

            edits = {p["id"] for kind, p, _ in pending if kind == "updated"}
            # Existing records may have genuine edits or unlocks in the same snapshot.
            new_ids = {p["id"] for kind, p, _ in pending if kind == "new_post"}
            quiet = (backfill & new_ids) | (edits if len(edits) >= BATCH_THRESHOLD else set())
            for kind, post, revision_id in pending:
                if post["id"] not in quiet:
                    self._event(db, when, kind, post["id"], revision_id=revision_id, url=post["url"],
                                locked=post["locked"], createdAt=post["createdAt"], editedAt=post["editedAt"])
            if quiet:
                self._event(db, when, "batch_filtered", source="posts", count=len(quiet), ids=sorted(quiet))
            if baseline:
                self._event(db, when, "baseline", count=len(snapshot["posts"]))
            elif old_state.get("viewer") != snapshot["viewer"]:
                self._event(db, when, "access_changed", previous=old_state.get("viewer"), viewer=snapshot["viewer"])
            if old_state.get("consecutive_failures", 0):
                self._event(db, when, "recovered")
            locked_count = sum(p["locked"] for p in snapshot["posts"])
            warning = None
            if snapshot["auth_configured"] and (snapshot["viewer"] not in ("member", "owner") or locked_count):
                warning = "已配置凭据，但部分或全部正文仍受限；请检查会员有效期和登录态"
            truncated = old_state.get("truncated", False) if incremental else snapshot["truncated"]
            if not incremental:
                self._update(db, last_full_poll=when, full_count=len(posts))
            if truncated:
                warning = (warning + "；" if warning else "") + "已达到分页上限，较旧帖子尚未覆盖"
            self._update(db, initialized=True, last_attempt=started_at, last_success=when,
                         last_error=None, error_code=None, consecutive_failures=0,
                         viewer=snapshot["viewer"], auth_configured=snapshot["auth_configured"],
                         source_total=snapshot["total"], pages=snapshot["pages"], truncated=truncated, incremental=incremental,
                         last_post_count=len(snapshot["posts"]), last_locked_count=locked_count,
                         warning=warning, next_poll_at=None)
            db.execute("INSERT INTO polls(started_at,finished_at,ok,post_count,new_count,changed_count) VALUES(?,?,?,?,?,?)",
                       (started_at, when, 1, len(snapshot["posts"]), new_count, changed_count))
            self._trim_polls(db)
        return {"baseline": baseline, "posts": len(snapshot["posts"]), "new": new_count, "changed": changed_count,
                "viewer": snapshot["viewer"], "warning": warning}

    @staticmethod
    def event_post(db, event):
        # Two polls can finish in the same second. Never attach a later edit
        # (including a filtered one) to an older notification.
        revision_id = json.loads(event["details_json"]).get("revision_id")
        if revision_id is not None:
            row = db.execute("SELECT payload_json FROM revisions WHERE id=? AND post_id=?",
                             (revision_id, event["post_id"])).fetchone()
        else:
            row = db.execute("SELECT payload_json FROM revisions WHERE post_id=? AND observed_at<=? "
                             "ORDER BY id DESC LIMIT 1", (event["post_id"], event["observed_at"])).fetchone()
        return json.loads(row[0]) if row else None

    def failure(self, error, started_at):
        when = now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self._state(db)
            failures = state.get("consecutive_failures", 0) + 1
            if state.get("error_code") != error.code:
                self._event(db, when, "monitor_error", code=error.code, message=str(error))
            self._update(db, last_attempt=started_at, last_error=str(error), error_code=error.code,
                         consecutive_failures=failures, next_poll_at=None)
            db.execute("INSERT INTO polls(started_at,finished_at,ok,error_code) VALUES(?,?,?,?)",
                       (started_at, when, 0, error.code))
            self._trim_polls(db)
        return failures

    def schedule(self, next_poll_at):
        with self.connect() as db:
            self._update(db, next_poll_at=next_poll_at)

    def status(self):
        with self.connect() as db:
            state = self._state(db)
            state["stored_posts"] = db.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
            state["readable_archived_posts"] = db.execute("SELECT COUNT(*) FROM posts WHERE full_json IS NOT NULL").fetchone()[0]
            state["event_count"] = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            state["latest_post"] = None
            row = db.execute("SELECT current_json FROM posts ORDER BY id DESC LIMIT 1").fetchone()
            if row:
                post = json.loads(row[0])
                state["latest_post"] = {k: post[k] for k in ("id", "createdAt", "editedAt", "locked", "url")}
        state["interval_seconds"] = self.config.post_interval_seconds or self.config.interval_seconds
        state["dashboard_url"] = f"http://127.0.0.1:{self.config.port}"
        state["healthy"] = False
        if state.get("last_success") and not state.get("last_error"):
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(state["last_success"].replace("Z", "+00:00"))).total_seconds()
            state["healthy"] = age <= state["interval_seconds"] * 2 + self.config.request_timeout * self.config.max_pages + 30
        return state

    def posts(self, limit=50):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM posts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for row in rows:
            post = json.loads(row["current_json"])
            post.update(firstSeen=row["first_seen"], lastSeen=row["last_seen"], cachedText=None, cachedAt=None)
            if post["locked"] and row["full_json"]:
                post["cachedText"] = json.loads(row["full_json"])["text"]
                post["cachedAt"] = row["full_seen"]
            result.append(post)
        return result

    def events(self, limit=50, after=None):
        with self.connect() as db:
            # With a cursor, return oldest unseen first so a consumer cannot skip a burst.
            order = "ASC" if after is not None else "DESC"
            rows = db.execute(f"SELECT * FROM events WHERE id > ? ORDER BY id {order} LIMIT ?", (after or 0, limit)).fetchall()
        return [{"id": r["id"], "observedAt": r["observed_at"], "type": r["event_type"],
                 "postId": r["post_id"], "details": json.loads(r["details_json"])} for r in rows]

    def revisions(self, post_id, limit=100):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM revisions WHERE post_id=? ORDER BY id DESC LIMIT ?", (post_id, limit)).fetchall()
        return [{"id": r["id"], "observedAt": r["observed_at"], "type": r["kind"],
                 "post": json.loads(r["payload_json"])} for r in rows]
