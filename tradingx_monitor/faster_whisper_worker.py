"""Transcribe locally in the optional faster-whisper environment."""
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


def transcribe(model_dir, video):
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
            window = WINDOW_SECONDS * SAMPLE_RATE
            overlap = OVERLAP_SECONDS * SAMPLE_RATE
            for start in range(0, total, window):
                end = min(total, start + window)
                offset = max(0, start - overlap)
                audio.setpos(offset)
                pcm = audio.readframes(min(total, end + overlap) - offset)
                samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
                segments, _ = model.transcribe(samples, language="zh", beam_size=5, vad_filter=False,
                                               word_timestamps=True)
                yield from window_transcript(segments, offset / SAMPLE_RATE, start / SAMPLE_RATE, end / SAMPLE_RATE)


if __name__ == "__main__":
    print(json.dumps(list(transcribe(*sys.argv[1:])), ensure_ascii=False))
