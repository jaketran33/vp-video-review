#!/usr/bin/env python3
"""Transcribe one voice-review session on this computer with Whisper and add it as notes.

VP Video Review runs this automatically (inside the .venv made by "Set Up Voice Notes")
as soon as you stop a voice recording. You can also run it by hand:
  .venv/bin/python auto_transcribe.py reviews/voice/<video>__<session>.map.json

Optional files next to this script:
  whisper_model.txt  one word: small.en (default, fast) or medium.en (more accurate, slower)
  vocab.txt          names and words Whisper should expect, one per line
  fixes.txt          automatic corrections, one per line:  wrong words => right words
"""
import json
import math
import os
import re
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import voice_to_notes  # noqa: E402

DEFAULT_VOCAB = ["B-roll", "A-roll", "voiceover", "jump cut", "keyframe", "lower third", "crossfade", "thumbnail"]
DEFAULT_FIXES = [("B roll", "B-roll"), ("a roll ", "A-roll ")]


def read_lines(name):
    try:
        with open(os.path.join(HERE, name), encoding="utf-8-sig") as f:
            return [l.strip() for l in f if l.strip() and not l.strip().startswith("#")]
    except FileNotFoundError:
        return []


def model_name():
    for l in read_lines("whisper_model.txt"):
        return l
    return os.environ.get("VR_WHISPER_MODEL", "small.en")


def fixes():
    out = list(DEFAULT_FIXES)
    for l in read_lines("fixes.txt"):
        if "=>" in l:
            a, b = l.split("=>", 1)
            if a.strip():
                out.append((a.strip(), b.strip()))
    return out


def apply_fixes(text, fx):
    for a, b in fx:
        text = re.sub(re.escape(a), b, text, flags=re.I)
    return text


_LOCK = threading.Lock()


def update_map(path, **kw):
    with _LOCK:
        try:
            with open(path, encoding="utf-8") as f:
                m = json.load(f)
            m.update(kw)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(m, f)
            os.replace(path + ".tmp", path)
        except Exception:
            pass


class Progress:
    """Writes overall progress (0..1) to the map so the app can draw a real progress bar.
    Steps that give no feedback (loading the model, the pre-pass over the audio) creep forward on a timer
    based on how long they usually take; the transcription itself reports exactly how far it has got."""
    def __init__(self, path):
        self.path, self.p, self.phase, self.stop = path, 0.0, None, False
        if path:
            threading.Thread(target=self._tick, daemon=True).start()

    def set(self, p, stage):
        self.phase = None
        self.p = max(self.p, p)
        if self.path:
            update_map(self.path, progress=round(min(0.99, self.p), 3), stage=stage)

    def creep(self, lo, hi, seconds, stage):
        self.set(lo, stage)
        self.phase = (lo, hi, max(1.0, seconds), time.time(), stage)

    def _tick(self):
        while not self.stop:
            time.sleep(0.5)
            ph = self.phase
            if ph:
                lo, hi, sec, t0, stage = ph
                p = lo + (hi - lo) * (1 - math.exp(-(time.time() - t0) / sec))
                if p - self.p > 0.002 and self.phase is ph:
                    self.p = p
                    update_map(self.path, progress=round(p, 3), stage=stage)


def transcribe(audio_path, map_path=None, duration=None, prog=None):
    from faster_whisper import WhisperModel
    prog = prog or Progress(None)
    duration = duration or 0
    vocab = DEFAULT_VOCAB + read_lines("vocab.txt")
    prog.creep(0.01, 0.06, 4, "loading")
    model = WhisperModel(model_name(), device="cpu", compute_type="int8")
    kw = dict(vad_filter=True, vad_parameters={"min_silence_duration_ms": 700}, beam_size=5,
              condition_on_previous_text=False, word_timestamps=True)
    def run_model(audio):
        try:
            return model.transcribe(audio, hotwords=", ".join(vocab), **kw)[0]
        except TypeError:  # older faster-whisper without hotwords
            return model.transcribe(audio, initial_prompt=", ".join(vocab), **kw)[0]
    prog.creep(0.06, 0.14, max(2, duration * 0.012), "preparing")
    try:
        segs = run_model(audio_path)
    except Exception:
        # fall back to decoding with ffmpeg if the bundled decoder can't read the file
        import shutil, subprocess
        import numpy as np
        if not shutil.which("ffmpeg"):
            raise
        pcm = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", audio_path, "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
                             capture_output=True, check=True).stdout
        segs = run_model(np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0)
    out, last = [], 0.0
    for s in segs:
        if duration and time.time() - last > 0.5:
            last = time.time()
            prog.set(0.15 + 0.82 * min(1.0, s.end / duration), "transcribing")
        w = [x for x in (s.words or []) if x.word.strip()]
        st, en = (w[0].start, w[-1].end) if w else (s.start, s.end)
        out.append({"start": round(float(st), 2), "end": round(float(en), 2), "text": s.text.strip(),
                    "words": [[round(float(x.start), 2), round(float(x.end), 2), x.word] for x in w]})
    return out


def run(map_path):
    map_path = os.path.abspath(map_path)
    with open(map_path, encoding="utf-8") as f:
        m = json.load(f)
    rec = os.path.join(os.path.dirname(map_path), m.get("recording_file", ""))
    if not os.path.exists(rec):
        raise FileNotFoundError("recording not found: " + rec)
    update_map(map_path, transcribing=True, transcribe_error=None, transcribe_started=time.time(), progress=0.01, stage="loading")
    t0 = time.time()
    prog = Progress(map_path)
    segs = transcribe(rec, map_path, m.get("duration"), prog)
    prog.set(0.98, "saving")
    prog.stop = True
    fx = fixes()
    for s in segs:
        s["text"] = apply_fixes(s["text"], fx)
    with open(map_path[: -len(".map.json")] + ".segments.json", "w", encoding="utf-8") as f:
        json.dump(segs, f, indent=1)
    n = voice_to_notes.merge(map_path, segs, fix=lambda t: apply_fixes(t, fx))
    print(f"{os.path.basename(map_path)}: {n} notes in {time.time() - t0:.0f}s", flush=True)
    return n


if __name__ == "__main__":
    mp = sys.argv[1]
    try:
        run(mp)
    except Exception as e:
        traceback.print_exc()
        update_map(mp, transcribing=False, transcribe_error=f"{type(e).__name__}: {e}"[:300])
        sys.exit(1)
