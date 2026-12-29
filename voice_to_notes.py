#!/usr/bin/env python3
"""Turn a transcribed voice-review session into timestamped notes.

Usage:
  python3 voice_to_notes.py --map reviews/voice/<stem>__<session>.map.json --segments segments.json

segments.json is Whisper output: [{"start": sec, "end": sec, "text": "..."}] in recording time.
Each spoken chunk (split on pauses of --gap seconds or on a seek) becomes a note pinned to the video
time you were looking at when you started talking. If the video was playing, the note is pulled back
--offset seconds, since you usually react just after something happens.
"""
import argparse
import bisect
import json
import os
import shutil
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import review  # noqa: E402  (reuses tc() and write_markdown())


def video_time(samples, ts, t):
    i = max(0, bisect.bisect_right(ts, t) - 1)
    s = samples[i]
    v = s["v"] + ((t - s["t"]) * s.get("r", 1) if s.get("p") else 0)
    return max(0.0, v), bool(s.get("p"))


def remux(src, base):
    ext = os.path.splitext(src)[1].lower()
    out = base + (".m4a" if ext in (".m4a", ".mp4") else ".ogg")
    if not shutil.which("ffmpeg"):
        return remux_av(src, out)
    args = ["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vn", "-c:a", "copy"]
    if out.endswith(".m4a"):
        args += ["-movflags", "+faststart"]
    r = subprocess.run(args + [out])
    return out if r.returncode == 0 and os.path.exists(out) else src


def remux_av(src, out):
    """No ffmpeg on this computer: copy the audio into a seekable file with PyAV (installed with faster-whisper)."""
    try:
        import av
        with av.open(src) as inp:
            ain = inp.streams.audio[0]
            with av.open(out, "w") as o:
                try:
                    aout = o.add_stream_from_template(ain)
                except AttributeError:
                    aout = o.add_stream(template=ain)
                for pkt in inp.demux(ain):
                    if pkt.dts is None:
                        continue
                    pkt.stream = aout
                    o.mux(pkt)
        return out if os.path.exists(out) and os.path.getsize(out) > 0 else src
    except Exception:
        return src


SENT_END = (".", "?", "!")
FILLER = {"um", "umm", "uh", "uhh", "ah", "hmm", "mm", "er", "like", "so", "okay", "ok", "yeah"}


def build_notes(m, segs, gap=2.0, offset=1.0, move=2.0, max_range=25.0):
    """Split what you said into notes and pin each one to the frame you were looking at.

    Works word by word (Whisper word timestamps; falls back to whole segments for old transcripts).
    A new note starts when you:
      - stop talking for `gap` seconds, or
      - pause or scrub the video to a different spot (more than `move` seconds away) and then start a new
        sentence (or take a breath); the note is pinned where the video settled, not mid-scrub.
    If the video kept playing while you talked, the note becomes a range (in -> out) covering what played,
    and a long running comment is cut at a sentence end once it covers more than `max_range` seconds.
    """
    samples = sorted(m["samples"], key=lambda s: s["t"])
    ts = [s["t"] for s in samples]
    moves = [s["t"] for s in samples if s.get("k") in ("seeked", "pause")]

    words = []
    for sg in segs:
        ws = sg.get("words") or []
        if ws:
            words += [{"s": float(a), "e": float(b), "w": str(w)} for a, b, w in ws if str(w).strip()]
        elif sg.get("text", "").strip():
            words.append({"s": float(sg["start"]), "e": float(sg["end"]), "w": " " + sg["text"].strip()})
    words.sort(key=lambda x: x["s"])
    for x in words:
        x["v"], x["p"] = video_time(samples, ts, x["s"])

    def moved_between(a, b):
        i = bisect.bisect_right(moves, a)
        return i < len(moves) and moves[i] <= b

    def new_note(w):
        return {"words": [w], "home": w["v"], "pending": False}

    notes, cur = [], None
    for w in words:
        if cur is None:
            cur = new_note(w)
            continue
        prev = cur["words"][-1]
        jumped = moved_between(prev["s"], w["s"])
        if jumped:
            cur["pending"] = True
        soft = prev["w"].strip().endswith(SENT_END) or w["s"] - prev["e"] >= 0.6
        split = w["s"] - prev["e"] >= gap
        if not split and soft and cur["pending"]:
            if abs(w["v"] - cur["home"]) > move:
                split = True
            else:
                cur["pending"], cur["home"] = False, w["v"]
        if not split and soft and not cur["pending"] and w["p"] and w["v"] - cur["words"][0]["v"] > max_range:
            split = True
        if split:
            notes.append(cur)
            cur = new_note(w)
        else:
            cur["words"].append(w)
            if not cur["pending"]:
                cur["home"] = w["v"]
    if cur:
        notes.append(cur)

    # tidy up fragments: filler ("umm") or a few words that trail off mid-sentence while scrubbing
    def short(n):
        return len(n["words"]) <= 3
    def ends(n):
        return n["words"][-1]["w"].strip().endswith(SENT_END)
    def filler(n):
        return all(x["w"].strip(" ,.?!").lower() in FILLER for x in n["words"])
    def near(a, b):
        return b["words"][0]["s"] - a["words"][-1]["e"] < 5.0
    merged = []
    for n in notes:
        if merged and near(merged[-1], n) and (filler(merged[-1]) or (short(merged[-1]) and not ends(merged[-1]))):
            n["words"] = merged.pop()["words"] + n["words"]          # "I" ... "want you to remove..."
        if merged and near(merged[-1], n) and short(n) and not ends(merged[-1]):
            merged[-1]["words"] += n["words"]                       # "...from 27 minutes 29 to" ... "2735."
            continue
        merged.append(n)
    merged = [n for n in merged if not filler(n)]

    out = []
    for n in merged:
        ws = n["words"]
        # pin to where the video settled: the first word not spoken in the middle of a scrub
        anchor = next((x for x in ws if not moved_between(x["s"] - 0.3, x["s"] + 1.0)), ws[-1])
        vin = max(0.0, anchor["v"] - (offset if anchor["p"] else 0))
        vend, _ = video_time(samples, ts, ws[-1]["e"])
        out.append({"start": ws[0]["s"], "end": ws[-1]["e"], "text": "".join(x["w"] for x in ws).strip(),
                    "in": round(vin, 3), "out": round(vend, 3) if vend - vin > 3.0 else None})
    return out


def merge(map_path, segs, gap=2.0, offset=1.0, fix=None):
    """Turn Whisper segments (recording time) into notes on the video's review. Returns the number of notes."""
    with open(map_path, encoding="utf-8") as f:
        m = json.load(f)
    voice_dir = os.path.dirname(os.path.abspath(map_path))
    reviews_dir = os.path.dirname(voice_dir)
    base = os.path.join(voice_dir, os.path.basename(map_path)[: -len(".map.json")])
    session = m["session"]
    groups = build_notes(m, segs, gap, offset)
    for g in groups:
        if fix:
            g["text"] = fix(g["text"])

    rec_file = os.path.join(voice_dir, m.get("recording_file", ""))
    audio = remux(rec_file, base) if os.path.exists(rec_file) else rec_file
    audio_name = os.path.basename(audio)

    rpath = os.path.join(reviews_dir, m["review_file"])
    if os.path.exists(rpath):
        with open(rpath, encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = {"video": m.get("video"), "path": m.get("video_path"), "fps": m.get("fps", 23.976), "comments": []}
    data["comments"] = [c for c in data.get("comments", []) if c.get("session") != session]

    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    now_ts = time.time()
    for g in groups:
        data["comments"].append({
            "id": uuid.uuid4().hex[:8], "in": round(g["in"], 3), "out": g["out"], "text": g["text"],
            "author": "Me", "source": "voice", "session": session, "created": now, "created_ts": now_ts,
            "resolved": False, "replies": [],
            "audio": {"file": audio_name, "start": round(g["start"], 2), "end": round(g["end"], 2)},
        })
    data["comments"].sort(key=lambda c: c.get("in", 0))
    data["updated"] = now
    data["updated_ts"] = now_ts
    tmp = rpath + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, rpath)
    review.write_markdown(data, rpath[:-5] + ".md")

    fps = data.get("fps") or 24
    with open(base + ".transcript.txt", "w", encoding="utf-8") as f:
        for g in groups:
            rng = f" - {review.tc(g['out'], fps)}" if g["out"] is not None else ""
            f.write(f"[{review.tc(g['in'], fps)}{rng}] {g['text']}\n")

    with open(map_path, encoding="utf-8") as f:
        m = json.load(f)
    m.update({"transcribed": True, "notes": len(groups), "audio_file": audio_name, "transcribed_at": now,
              "transcribing": False, "transcribe_error": None})
    with open(map_path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(m, f)
    os.replace(map_path + ".tmp", map_path)
    return len(groups)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--map", required=True)
    ap.add_argument("--segments", required=True)
    ap.add_argument("--gap", type=float, default=2.0)
    ap.add_argument("--offset", type=float, default=1.0)
    a = ap.parse_args()
    with open(a.segments, encoding="utf-8") as f:
        segs = json.load(f)
    with open(a.map, encoding="utf-8") as f:
        rf = json.load(f)["review_file"]
    n = merge(a.map, segs, a.gap, a.offset)
    print(f"{n} voice notes added to {rf}")


if __name__ == "__main__":
    main()
