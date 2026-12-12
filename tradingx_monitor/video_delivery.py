"""Shared release-only policy for QQ and Telegram, inside the outbox transaction."""
import json

from .store import now
from .videos import format_video


class VideoDelivery:
    def __init__(self, channel):
        self.table, self.target = {
            "qq": ("qq_outbox", "group_openid"),
            "telegram": ("telegram_outbox", "target_key"),
        }[channel]

    def retire_updates(self, db):
        # Leave sent/uncertain rows alone. They may have already reached the user.
        db.execute(f"""UPDATE {self.table} SET status='cancelled',error_code='metadata_only',updated_at=?
                       WHERE status='pending' AND event_id IN
                       (SELECT id FROM events WHERE event_type='video_updated')""", (now(),))

    def notice(self, db, event, destination):
        if event["event_type"] != "video_new":
            return None
        video = json.loads(event["details_json"])["video"]
        previous = db.execute(f"""
            SELECT 1 FROM {self.table} o JOIN events e ON e.id=o.event_id
            WHERE o.{self.target}=? AND o.message_type='video' AND e.event_type='video_new'
              AND json_extract(e.details_json,'$.video.id')=? LIMIT 1
        """, (destination, video["id"])).fetchone()
        if previous:
            return None
        return format_video(video, observed_at=event["observed_at"])

    def files(self, db, destination, floor=0):
        # Reconciliation also runs after the event cursor has advanced. Exclude
        # old metadata jobs here even if they completed before this upgrade.
        rows = db.execute(f"""
            WITH delivered AS (
                SELECT o.asset_key,old.sha256
                FROM {self.table} o LEFT JOIN video_files old ON old.asset_key=o.asset_key
                WHERE o.{self.target}=? AND o.message_type IN ('video_file','video_link')
                  AND o.status!='cancelled'
            )
            SELECT j.event_id,j.video_json,j.asset_key,f.size,f.sha256
            FROM video_download_jobs j
            JOIN video_files f ON f.asset_key=j.asset_key
            JOIN events e ON e.id=j.event_id
            WHERE j.status='ready' AND j.event_id>?
              AND e.event_type IN ('video_new','video_stream_ready','video_download_requested')
              AND j.asset_key NOT IN (SELECT asset_key FROM delivered WHERE asset_key IS NOT NULL)
              AND f.sha256 NOT IN (SELECT sha256 FROM delivered WHERE sha256 IS NOT NULL)
            ORDER BY j.id LIMIT 100
        """, (destination, floor)).fetchall()
        seen = set()
        for row in rows:
            if row["sha256"] not in seen:
                seen.add(row["sha256"])
                yield row
