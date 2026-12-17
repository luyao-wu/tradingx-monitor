"""Collect the site's published Glassnode reports under the current member session."""
import argparse
from datetime import date
import hashlib
import os
import re
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import Request

from .client import Client, FetchError, read_token, retry_after_seconds
from .config import SOURCE, load_config
from .images import MAX_IMAGE_BYTES, image_format
from .runner import lock
from .store import Store, encode, now

API = SOURCE + "/api/sharing-articles"
UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
TITLE = re.compile(r"glassnode链上周报第([0-9]{1,2})周", re.I)


def require(valid):
    if not valid:
        raise FetchError("weekly_schema", "周报格式或目录分页异常")


def catalogue(client, token):
    reports, seen = [], set()
    total = None
    for _ in range(100):
        page = client._get(f"{API}?limit=30&offset={len(seen)}", token)
        if total is None:
            total = page.get("total")
        items = page.get("articles")
        require(type(total) is int and page.get("total") == total and isinstance(items, list))
        for item in items:
            key = item["id"]
            require(UUID.fullmatch(key) and key not in seen)
            seen.add(key)
            match = TITLE.fullmatch("".join(item["title"].split()))
            if not match or item.get("status") != "published":
                continue
            week = int(match[1])
            require(1 <= week <= 53)
            day = date.fromisoformat(item["publishedDate"]).isoformat()
            reports.append(dict(id=key, date=day, week=week, title=item["title"]))
        if len(seen) == total:
            return sorted(reports, key=lambda r: (r["date"], r["week"]))
        require(items and len(seen) < total)
    raise FetchError("weekly_pages", "周报目录超过分页上限")


def article(client, token, report):
    data = client._get(API + "?id=" + report["id"], token)["article"]
    require(data.get("id") == report["id"] and data.get("status") == "published"
            and data.get("title") == report["title"] and data.get("publishedDate") == report["date"]
            and not data.get("locked"))
    blocks = data.get("blocks")
    require(isinstance(blocks, list) and 0 < len(blocks) <= 1000)
    for block in blocks:
        if block["type"] == "image":
            require(UUID.fullmatch(block["id"]) and isinstance(block.get("caption", ""), str))
        else:
            require(block["type"] in ("paragraph", "heading", "code") and isinstance(block["text"], str))
    require(any(b.get("text", "").strip() for b in blocks))
    return blocks


def chart(client, token, report, key):
    require(UUID.fullmatch(key))
    req = Request(SOURCE + "/api/sharing-images?id=" + key, headers={
        "Authorization": "Bearer " + token, "Accept": "image/*",
        "Referer": SOURCE + "/sharing/" + report["id"], "User-Agent": "TradingX-Local-Monitor/1.0"})
    for attempt in range(3):
        try:
            with client.opener.open(req, timeout=client.config.request_timeout) as response:
                data = response.read(MAX_IMAGE_BYTES + 1)
            require(len(data) <= MAX_IMAGE_BYTES)
            image_format(data)
            return data
        except HTTPError as exc:
            delay = retry_after_seconds(exc.headers.get("Retry-After"))
            if exc.code not in (408, 500, 502, 503, 504) or attempt == 2 or delay > 30:
                raise FetchError(f"weekly_image_{exc.code}", "周报图片读取失败", delay) from None
        except OSError:
            if attempt == 2:
                raise FetchError("weekly_network", "周报图片网络错误") from None
            delay = 0
        time.sleep(max(delay, 2 ** attempt))


def build(client, token, report, blocks, path):
    from .weekly_pdf import render

    def read(key):
        time.sleep(0.4)
        return chart(client, token, report, key)

    return render(report, blocks, read, path)


def file_info(store, key):
    if not UUID.fullmatch(key or ""):
        return None
    with store.connect() as db:
        row = db.execute("SELECT * FROM weekly_reports WHERE id=?", (key,)).fetchone()
    path = store.config.root / "data" / "weekly" / (key + ".pdf")
    if row is None or not path.is_file():
        return None
    name = f"Glassnode_链上周报_第{row['week']}周_{row['published']}.pdf"
    return name, path, row["sha256"]


def enqueue(store, target, report, path, pages, charts):
    from .video_downloads import QQ_MAX_BYTES
    require(0 < path.stat().st_size <= QQ_MAX_BYTES)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    key = report["id"]
    caption = (f"Glassnode 链上周报 第{report['week']}周 · {report['date']}\n"
               f"全文 PDF · {pages} 页 · {charts} 张图\n{SOURCE}/sharing/{key}")
    stamp = now()
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM weekly_reports WHERE id=?", (key,)).fetchone():
            return
        os.replace(path, path.parent / (key + ".pdf"))
        event = db.execute("""INSERT INTO events(observed_at,event_type,details_json)
                         VALUES(?,'weekly_report',?)""", (stamp, encode(report))).lastrowid
        db.execute("INSERT INTO weekly_reports VALUES(?,?,?,?,?,?,?)",
                   (key, report["date"], report["week"], pages, charts, digest.hexdigest(), event))
        db.execute("""INSERT INTO qq_outbox(event_id,part,group_openid,content,updated_at,message_type,asset_key)
                      VALUES(?,1,?,?,?,'weekly_pdf',?)""", (event, target, caption, stamp, key))


def sync(store, *, enable=False, builder=build, client=None):
    from .qq_push import QQQueue, load_settings
    settings = load_settings(store.config)
    target = settings.get("group_openid")
    if not settings.get("enabled") or not target:
        raise FetchError("weekly_unbound", "QQ 未启用或未绑定")
    QQQueue(store)  # Initialize the outbox schema even before the worker starts.
    identity = hashlib.sha256(target.encode()).hexdigest()
    with store.connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS weekly_reports(
            id TEXT PRIMARY KEY, published TEXT NOT NULL, week INTEGER NOT NULL,
            pages INTEGER NOT NULL, charts INTEGER NOT NULL, sha256 TEXT NOT NULL,
            event_id INTEGER UNIQUE NOT NULL)""")
        state = store._state(db)
        if not state.get("weekly_target") and enable:
            store._update(db, weekly_target=identity)
        elif state.get("weekly_target") != identity:
            raise FetchError("weekly_target", "未启用周报或 QQ 目标已变化")
        known = {row[0] for row in db.execute("SELECT id FROM weekly_reports")}
    token = read_token(store.config)
    if not token:
        raise FetchError("auth_required", "周报需要会员登录")
    client = client or Client(store.config)
    reports = catalogue(client, token)
    folder = store.config.root / "data" / "weekly"
    folder.mkdir(mode=0o700, exist_ok=True)
    queued = []
    for report in reports:
        if report["id"] in known:
            continue
        blocks = article(client, token, report)
        with tempfile.NamedTemporaryFile(dir=folder, suffix=".pdf", delete=False) as tmp:
            path = folder / os.path.basename(tmp.name)
        try:
            pages, charts = builder(client, token, report, blocks, path)
            require(pages > 0 and charts == sum(b["type"] == "image" for b in blocks))
            enqueue(store, target, report, path, pages, charts)
            queued.append(report["week"])
        finally:
            path.unlink(missing_ok=True)
    with store.connect() as db:
        store._update(db, weekly_last_success=now(), weekly_error=None, weekly_retry_at=0)
    return {"reports": len(reports), "queued_weeks": queued}


def main():
    parser = argparse.ArgumentParser(description="Glassnode weekly reports to bound QQ")
    parser.add_argument("action", choices=("enable", "poll"))
    args = parser.parse_args()
    store = Store(load_config())
    with lock(store.config, "weekly.lock"):
        with store.connect() as db:
            if store._state(db).get("weekly_retry_at", 0) > time.time():
                return 0
        try:
            print(encode(sync(store, enable=args.action == "enable")))
        except Exception as exc:
            code = exc.code if isinstance(exc, FetchError) else type(exc).__name__
            with store.connect() as db:
                store._update(db, weekly_error=code, weekly_retry_at=time.time() + getattr(exc, "retry_after", 0))
            print("weekly_failed", code, file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
