"""Transcribe locally in the optional faster-whisper environment."""
import hashlib
import sqlite3
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import wave

SAMPLE_RATE = 16000
WINDOW_SECONDS = 90
OVERLAP_SECONDS = 4


def window_transcript(segments, offset, start, stop):
    for segment in segments:
        words = [word for word in segment.words or ()
                 if start <= offset + (word.start + word.end) / 2 < stop]
        text = "".join(word.word for word in words).strip()
        if text:
            yield {"start": round(max(start, offset + words[0].start) * 1000), "text": text}


class WindowCache:
    """Commit complete windows only. A changed file, model or decoder invalidates the cache."""
    def __init__(self, database, asset, signature, total):
        self.database, self.asset, self.signature, self.total = database, asset, signature, total

    def load(self, start, end):
        db = sqlite3.connect(self.database,timeout=15)
        try:
            row = db.execute("""SELECT payload FROM asr_windows WHERE asset_key=? AND signature=?
                AND start_frame=? AND end_frame=? AND total_frames=?""",
                (self.asset,self.signature,start,end,self.total)).fetchone()
            if row:
                try:
                    value = json.loads(row[0])
                    if isinstance(value,list) and all(isinstance(r,dict) and isinstance(r.get("text"),str)
                            and type(r.get("start")) is int for r in value):
                        return value
                except ValueError:
                    pass
        finally:
            db.close()

    def save(self,start,end,rows):
        db = sqlite3.connect(self.database,timeout=15)
        try:
            with db:
                db.execute("INSERT OR REPLACE INTO asr_windows VALUES(?,?,?,?,?,?)",
                    (self.asset,self.signature,start,end,self.total,json.dumps(rows,ensure_ascii=False)))
                db.execute("""UPDATE video_summary_jobs SET updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
                            WHERE asset_key=? AND status='pending'""",(self.asset,))
        finally:
            db.close()


def transcribe(model_dir, video, database=None, asset=None, checksum=None):
    from faster_whisper import WhisperModel
    import numpy as np

    model = WhisperModel(model_dir, device="cpu", compute_type="int8", cpu_threads=2, num_workers=1,
                         local_files_only=True)
    with tempfile.TemporaryDirectory(prefix="tradingx-int8-audio-") as temp:
        wav = Path(temp) / "speech.wav"
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-i", video, "-map", "0:a:0",
             "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(wav)],
            check=True, timeout=180,
        )
        with wave.open(str(wav), "rb") as audio:
            total = audio.getnframes()
            cache = None
            if database:
                stat = Path(video).stat()
                model_path = Path(model_dir).resolve()
                stamp = (checksum,stat.st_size,stat.st_mtime_ns,str(model_path),
                         (model_path/'model.bin').stat().st_mtime_ns,WINDOW_SECONDS,OVERLAP_SECONDS,
                         SAMPLE_RATE,"int8-zh-beam5-v1")
                cache = WindowCache(database,asset,hashlib.sha256(json.dumps(stamp).encode()).hexdigest(),total)
            window = WINDOW_SECONDS * SAMPLE_RATE
            overlap = OVERLAP_SECONDS * SAMPLE_RATE
            for start in range(0, total, window):
                end = min(total, start + window)
                if cache:
                    saved = cache.load(start,end)
                    if saved is not None:
                        yield from saved
                        continue
                offset = max(0, start - overlap)
                audio.setpos(offset)
                pcm = audio.readframes(min(total, end + overlap) - offset)
                samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
                segments, _ = model.transcribe(samples, language="zh", beam_size=5, vad_filter=False,
                                               word_timestamps=True)
                rows = list(window_transcript(segments, offset / SAMPLE_RATE, start / SAMPLE_RATE, end / SAMPLE_RATE))
                if cache:
                    cache.save(start,end,rows)
                yield from rows


if __name__ == "__main__":
    print(json.dumps(list(transcribe(*sys.argv[1:])), ensure_ascii=False))
