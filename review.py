#!/usr/bin/env python3
"""VP Video Review by Viral Profits: leave timestamped notes on your video edits, offline.

Serves videos from this folder (and any extra folders listed in roots.txt)
to a browser player where you leave timestamped comments. Comments are saved
as JSON and Markdown in ./reviews/ so you, your editor or an AI assistant can read them.

Run:  python3 review.py          (or double-click the Open Video Review file for your computer)
"""
import hashlib
import shutil
import json
import queue
import struct
import platform
import subprocess
import os
import re
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
REVIEWS = os.path.join(HERE, "reviews")
PORT = int(os.environ.get("REVIEW_PORT", "8765"))
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
SKIP_DIRS = {"reviews", ".git", "__pycache__", "app", "$recycle.bin", "system volume information"}
MIME = {".mkv": "video/x-matroska", ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
        ".m4a": "audio/mp4", ".ogg": "audio/ogg", ".opus": "audio/ogg", ".jpg": "image/jpeg", ".png": "image/png"}
VOICE = os.path.join(REVIEWS, "voice")
SHOTS = os.path.join(REVIEWS, "shots")   # annotated frames (red box / arrow) attached to notes
SESSION_RE = re.compile(r"^[0-9]{8}T[0-9]{6}$")
LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# What gets listed (the "current drafts" rule):
#   root/                         videos sitting directly in a scanned folder
#   root/<video folder>/          the current drafts (full draft + section drafts)
#   root/<video folder>/Old Drafts/...   superseded drafts (shown dimmed, after current)
# Nothing else: footage, renders, clips in deeper folders are ignored.
# Video folders whose name starts with _ or . are skipped, plus any folder named
# in exclude.txt (one name per line).
# ---------------------------------------------------------------------------
def scan_mode():
    """'drafts' = current-drafts rule (the default). 'all' = every video in every subfolder.
    Change it by putting the word drafts or all in scan_mode.txt next to review.py."""
    try:
        with open(os.path.join(HERE, "scan_mode.txt"), encoding="utf-8-sig") as f:
            for line in f:
                w = line.strip().lower()
                if w in ("drafts", "all"):
                    return w
    except FileNotFoundError:
        pass
    return "drafts"


OLD_RE = re.compile(r"^[_\s]*old[\s_-]*drafts?\s*$", re.I)
ROOT_STATUS = []   # filled by roots(): what each roots.txt line resolved to
EXCLUDED = set()


def _clean_line(raw):
    s = raw.replace("\ufeff", "").strip()
    if not s or s.startswith("#"):
        return ""
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    if s.upper() == "DOWNLOADS":              # your Downloads folder (default)
        s = os.path.join(os.path.expanduser("~"), "Downloads")
    s = os.path.expandvars(os.path.expanduser(s))
    if re.fullmatch(r"[A-Za-z]:", s):          # bare drive "D:"
        s += os.sep
    if len(s) > 3:
        s = s.rstrip("/\\")
    return s


def load_excludes():
    out = set()
    cfg = os.path.join(HERE, "exclude.txt")
    try:
        with open(cfg, encoding="utf-8-sig") as f:
            for line in f:
                s = _clean_line(line)
                if s:
                    out.add(os.path.basename(s).lower())
    except FileNotFoundError:
        pass
    except Exception as e:
        print("Couldn't read exclude.txt:", e)
    return out


def roots():
    global EXCLUDED
    EXCLUDED = load_excludes()
    out = [("Video Review", HERE)]
    status = [{"line": "(this folder)", "path": HERE, "ok": True, "error": None}]
    cfg = os.path.join(HERE, "roots.txt")
    seen = {os.path.normcase(HERE)}
    if os.path.exists(cfg):
        with open(cfg, encoding="utf-8-sig", errors="replace") as f:
            for raw in f:
                p = _clean_line(raw)
                if not p:
                    continue
                ent = {"line": raw.strip(), "path": p, "ok": False, "error": None}
                status.append(ent)
                if any(ch in p for ch in "*?"):
                    ent["error"] = "Wildcards aren't supported. List the folder that holds your video folders, e.g. C:\\Users\\you\\Documents\\My Edits or /Users/you/Documents/My Edits"
                    continue
                if not os.path.isdir(p):
                    ent["error"] = "Folder not found"
                    continue
                ap = os.path.abspath(p)
                if os.path.normcase(ap) in seen:
                    ent["error"] = "Duplicate (already scanned)"
                    continue
                seen.add(os.path.normcase(ap))
                ent["ok"] = True
                ent["path"] = ap
                out.append((os.path.basename(ap.rstrip("/\\")) or ap, ap))
    ROOT_STATUS[:] = status
    return out


def _is_video(fn):
    return not fn.startswith(".") and os.path.splitext(fn)[1].lower() in VIDEO_EXT


def _skip_dir(name):
    n = name.lower()
    return n in SKIP_DIRS or name.startswith(".") or name.startswith("_") and not OLD_RE.match(name) or n in EXCLUDED


def candidate_files(root):
    """Yield (full_path, video_folder_name or None, is_old) per the current-drafts rule."""
    if scan_mode() == "all":
        for dp, dns, fns in os.walk(root):
            dns[:] = [x for x in dns if x.lower() not in SKIP_DIRS and not x.startswith(".")]
            for fn in fns:
                if _is_video(fn) and not fn.startswith("~$"):
                    yield os.path.join(dp, fn), None, False
        return
    try:
        top = list(os.scandir(root))
    except OSError as e:
        raise RuntimeError(f"Can't read folder: {e}")
    for e in top:
        try:
            if e.is_file() and _is_video(e.name):
                yield e.path, None, False
        except OSError:
            continue
    for d in top:
        try:
            if not d.is_dir() or _skip_dir(d.name):
                continue
            kids = list(os.scandir(d.path))
        except OSError:
            continue
        for e in kids:
            try:
                if e.is_file() and _is_video(e.name):
                    yield e.path, d.name, False
                elif e.is_dir() and OLD_RE.match(e.name):
                    for dp, dns, fns in os.walk(e.path):
                        dns[:] = [x for x in dns if not x.startswith(".")]
                        for fn in fns:
                            if _is_video(fn):
                                yield os.path.join(dp, fn), d.name, True
            except OSError:
                continue


def list_videos():
    vids = []
    rs = roots()
    per_root = []
    for ri, (label, root) in enumerate(rs):
        count, errs = 0, []
        try:
            for full, project, old in candidate_files(root):
                try:
                    rel = os.path.relpath(full, root)
                    st = os.stat(full)
                    rid = f"{ri}/{rel}"
                    rv = load_review(rid, create=False)
                    vids.append({
                        "id": rid, "name": os.path.basename(full), "folder": project or label,
                        "root": label, "project": project, "old": old,
                        "rel": rel, "size": st.st_size, "mtime": st.st_mtime,
                        "comments": len(rv["comments"]) if rv else 0,
                        "open": sum(1 for c in rv["comments"] if not c.get("resolved")) if rv else 0,
                    })
                    count += 1
                except Exception as e:
                    errs.append(f"{os.path.basename(full)}: {e}")
        except Exception as e:
            errs.append(str(e))
        per_root.append((root, count, errs))
    for root, count, errs in per_root:
        for ent in ROOT_STATUS:
            if ent["ok"] and os.path.normcase(ent["path"]) == os.path.normcase(root):
                ent["count"] = count
                ent["errors"] = errs[:20]
    vids.sort(key=lambda v: (v["old"], -v["mtime"]))
    return vids


def roots_report():
    list_videos()
    return {"roots": ROOT_STATUS, "excluded": sorted(EXCLUDED),
            "mode": scan_mode(),
            "rule": ("Lists videos directly inside each video folder plus its Old Drafts folder. Deeper folders are ignored."
                     if scan_mode() == "drafts" else "Lists every video in every subfolder.")}


def resolve(vid_id):
    """Map '<rootIndex>/<relpath>' to an absolute path, refusing escapes."""
    m = re.match(r"^(\d+)/(.+)$", vid_id or "")
    if not m:
        return None
    rs = roots()
    ri = int(m.group(1))
    if ri >= len(rs):
        return None
    root = rs[ri][1]
    full = os.path.abspath(os.path.join(root, m.group(2)))
    base = root.rstrip("/\\") + os.sep
    if not os.path.normcase(full).startswith(os.path.normcase(base)) or not os.path.isfile(full):
        return None
    return full


def move_to_trash(path):
    """Send a file to the macOS Trash / Windows Recycle Bin (recoverable), never a hard delete."""
    system = platform.system()
    if system == "Darwin":
        esc = path.replace("\\", "\\\\").replace('"', '\\"')
        r = subprocess.run(["osascript", "-e", f'tell application "Finder" to delete (POSIX file "{esc}" as alias)'],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError("Finder couldn't move it to the Trash. If macOS asked to let Terminal control Finder, "
                               "allow it in System Settings > Privacy & Security > Automation. " + r.stderr.strip())
    elif system == "Windows":
        ps = ("Add-Type -AssemblyName Microsoft.VisualBasic; "
              "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile($env:VR_TRASH_PATH, 'OnlyErrorDialogs', 'SendToRecycleBin')")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                           env={**os.environ, "VR_TRASH_PATH": path})
        if r.returncode != 0:
            raise RuntimeError("Couldn't move it to the Recycle Bin: " + r.stderr.strip())
    else:
        trash = os.path.expanduser("~/.local/share/Trash/files")
        os.makedirs(trash, exist_ok=True)
        os.replace(path, os.path.join(trash, os.path.basename(path)))
    if os.path.exists(path):
        raise RuntimeError("The file is still there after moving it to the Trash.")


def reveal(path):
    system = platform.system()
    if system == "Darwin":
        subprocess.Popen(["open", "-R", path])
    elif system == "Windows":
        subprocess.Popen(["explorer", "/select,", path])


def stem_of(full):
    return re.sub(r"[^A-Za-z0-9._ -]+", "_", os.path.splitext(os.path.basename(full))[0])


def _same_path(a, b):
    return bool(a) and bool(b) and os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def review_file_for(full):
    """Notes are keyed by file name (so a draft keeps its notes when it moves into Old Drafts),
    but two LIVE videos with the same name must never share a notes file: the second one
    gets <stem>__<pathhash>.json instead."""
    stem = stem_of(full)
    tag = hashlib.sha1(os.path.normcase(os.path.abspath(full)).encode("utf-8")).hexdigest()[:8]
    hashed = os.path.join(REVIEWS, f"{stem}__{tag}.json")
    if os.path.exists(hashed):
        return hashed
    base = os.path.join(REVIEWS, stem + ".json")
    if not os.path.exists(base):
        return base
    try:
        with open(base, encoding="utf-8") as f:
            owner = (json.load(f) or {}).get("path")
    except Exception:
        return base
    if not owner or _same_path(owner, full) or not os.path.isfile(owner):
        return base          # ours, or its video was moved/renamed: adopt it
    return hashed            # another video that still exists owns the plain name


def review_path(vid_id):
    full = resolve(vid_id)
    if not full:
        return None, None
    return full, review_file_for(full)


def voice_base(vid_id, session):
    full = resolve(vid_id)
    if not full or not SESSION_RE.match(session or ""):
        return None, None
    os.makedirs(VOICE, exist_ok=True)
    return full, os.path.join(VOICE, f"{stem_of(full)}__{session}")


def list_voice(vid_id):
    full = resolve(vid_id)
    if not full or not os.path.isdir(VOICE):
        return []
    prefix = stem_of(full) + "__"
    out = []
    for fn in sorted(os.listdir(VOICE)):
        if fn.startswith(prefix) and fn.endswith(".map.json"):
            try:
                with open(os.path.join(VOICE, fn), encoding="utf-8") as f:
                    m = json.load(f)
            except Exception:
                continue
            d = {k: m.get(k) for k in ("session", "started", "ended", "duration", "transcribed", "notes", "audio_file", "transcribe_error", "progress", "stage", "transcribe_started")}
            d["transcribing"] = os.path.join(VOICE, fn) in TRANSCRIBER["active"]
            d["queued"] = os.path.join(VOICE, fn) in TRANSCRIBER["queued"]
            out.append(d)
    return out


# --- auto-transcribe: Whisper runs on this computer in .venv (made by "Set Up Voice Notes") -----------
TRANSCRIBER = {"q": queue.Queue(), "queued": set(), "active": set(), "started": False}


def update_map_error(mp):
    try:
        with open(mp, encoding="utf-8") as f:
            m = json.load(f)
        m["transcribe_error"] = None
        with open(mp + ".tmp", "w", encoding="utf-8") as f:
            json.dump(m, f)
        os.replace(mp + ".tmp", mp)
    except Exception:
        pass


def venv_python():
    for p in (os.path.join(HERE, ".venv", "bin", "python3"), os.path.join(HERE, ".venv", "bin", "python"),
              os.path.join(HERE, ".venv", "Scripts", "python.exe")):
        if os.path.exists(p):
            return p
    return None


def _transcribe_worker():
    log = os.path.join(VOICE, "transcribe.log")
    while True:
        mp = TRANSCRIBER["q"].get()
        TRANSCRIBER["queued"].discard(mp)
        TRANSCRIBER["active"].add(mp)
        try:
            py = venv_python()
            if py:
                os.makedirs(VOICE, exist_ok=True)
                with open(log, "a", encoding="utf-8") as lf:
                    lf.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] {os.path.basename(mp)}\n")
                    lf.flush()
                    subprocess.run([py, os.path.join(HERE, "auto_transcribe.py"), mp], cwd=HERE,
                                   stdout=lf, stderr=subprocess.STDOUT)
        except Exception as e:
            print("  transcribe error:", e)
        finally:
            TRANSCRIBER["active"].discard(mp)


def queue_transcribe(map_path):
    if not venv_python() or not os.path.exists(os.path.join(HERE, "auto_transcribe.py")):
        return False
    map_path = os.path.abspath(map_path)
    if map_path in TRANSCRIBER["queued"] or map_path in TRANSCRIBER["active"]:
        return True
    if not TRANSCRIBER["started"]:
        TRANSCRIBER["started"] = True
        threading.Thread(target=_transcribe_worker, daemon=True).start()
    TRANSCRIBER["queued"].add(map_path)
    TRANSCRIBER["q"].put(map_path)
    return True


def pending_maps(prefix=None):
    out = []
    if not os.path.isdir(VOICE):
        return out
    for fn in sorted(os.listdir(VOICE)):
        if not fn.endswith(".map.json") or (prefix and not fn.startswith(prefix)):
            continue
        try:
            with open(os.path.join(VOICE, fn), encoding="utf-8") as f:
                m = json.load(f)
        except Exception:
            continue
        if m.get("ended") and not m.get("transcribed"):
            out.append(os.path.join(VOICE, fn))
    return out


# --- keyframe index: lets the player scrub big files (4K, long GOP) by showing the nearest keyframe while dragging ---
def _mp4_boxes(f, start, end):
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        h = f.read(8)
        if len(h) < 8: return
        sz, t = struct.unpack('>I4s', h); hl = 8
        if sz == 1: sz = struct.unpack('>Q', f.read(8))[0]; hl = 16
        elif sz == 0: sz = end - pos
        if sz < hl: return
        yield t, pos + hl, pos + sz
        pos += sz

def keyframe_times(path, limit=200000):
    """Presentation times (seconds) of the video keyframes in an MP4/MOV, read from the moov index.
    Returns [] for other containers or if anything looks off."""
    try:
        with open(path, 'rb') as f:
            size = os.fstat(f.fileno()).st_size
            moov = next(((s, e) for t, s, e in _mp4_boxes(f, 0, size) if t == b'moov'), None)
            if not moov: return []
            for t, s, e in _mp4_boxes(f, *moov):
                if t != b'trak': continue
                mdia = next(((s2, e2) for t2, s2, e2 in _mp4_boxes(f, s, e) if t2 == b'mdia'), None)
                if not mdia: continue
                kids = {t2: (s2, e2) for t2, s2, e2 in _mp4_boxes(f, *mdia)}
                if b'hdlr' not in kids or b'mdhd' not in kids or b'minf' not in kids: continue
                f.seek(kids[b'hdlr'][0] + 8)
                if f.read(4) != b'vide': continue
                f.seek(kids[b'mdhd'][0]); ver = f.read(1)[0]
                f.seek(kids[b'mdhd'][0] + (20 if ver == 1 else 12)); ts = struct.unpack('>I', f.read(4))[0] or 1
                # edit list: the first media_time is the offset to subtract
                offset = 0
                edts = next(((s2, e2) for t2, s2, e2 in _mp4_boxes(f, s, e) if t2 == b'edts'), None)
                if edts:
                    elst = next(((s3, e3) for t3, s3, e3 in _mp4_boxes(f, *edts) if t3 == b'elst'), None)
                    if elst:
                        f.seek(elst[0]); ev = f.read(1)[0]; f.seek(elst[0] + 4)
                        n = struct.unpack('>I', f.read(4))[0]
                        for _ in range(n):
                            if ev == 1: dur, mt = struct.unpack('>Qq', f.read(16))
                            else: dur, mt = struct.unpack('>Ii', f.read(8))
                            f.read(4)
                            if mt >= 0: offset = mt; break
                minf = kids[b'minf']
                stbl = next(((s2, e2) for t2, s2, e2 in _mp4_boxes(f, *minf) if t2 == b'stbl'), None)
                if not stbl: return []
                tb = {t2: (s2, e2) for t2, s2, e2 in _mp4_boxes(f, *stbl)}
                if b'stts' not in tb: return []
                if b'stss' not in tb: return []        # no sync table = every frame is a keyframe
                f.seek(tb[b'stss'][0] + 4); n = struct.unpack('>I', f.read(4))[0]
                if n > limit: return []
                sync = struct.unpack('>%dI' % n, f.read(4 * n))
                f.seek(tb[b'stts'][0] + 4); n = struct.unpack('>I', f.read(4))[0]
                stts = struct.unpack('>%dI' % (2 * n), f.read(8 * n))
                ctts = None
                if b'ctts' in tb:
                    f.seek(tb[b'ctts'][0]); cv = f.read(1)[0]; f.seek(tb[b'ctts'][0] + 4)
                    n = struct.unpack('>I', f.read(4))[0]
                    ctts = struct.unpack(('>%di' if cv == 1 else '>%dI') % (2 * n), f.read(8 * n))
                want = set(sync); out = []
                sample, dts = 1, 0
                ci, cleft = 0, (ctts[0] if ctts else 0)
                maxs = max(sync)
                for i in range(0, len(stts), 2):
                    cnt, delta = stts[i], stts[i + 1]
                    for _ in range(cnt):
                        co = 0
                        if ctts:
                            while cleft == 0 and ci + 2 < len(ctts): ci += 2; cleft = ctts[ci]
                            co = ctts[ci + 1]; cleft -= 1
                            if co >= 2**31: co -= 2**32
                        if sample in want: out.append(round(max(0, (dts + co - offset) / ts), 4))
                        sample += 1; dts += delta
                        if sample > maxs: return sorted(out)
                return sorted(out)
    except Exception:
        return []
    return []


KF_CACHE = {}


def changes_for(full):
    """Change markers for an export (your editor or AI assistant can write them with every revision): a sidecar '<video>.changes.json' next to the file
    ({"changes": [{"t", "dur", "label", "note"}]}), else the MP4's own chapter markers (ffprobe), else none."""
    if not full:
        return {"changes": []}
    stem = os.path.splitext(full)[0]
    base = re.sub(r"(_part\d+|_\d+MB|_4K|_1080p?)+$", "", stem, flags=re.I)   # the 10 MB / 20 MB / 4K copies share the full export's changes
    for side in (stem + ".changes.json", base + ".changes.json"):
        if os.path.isfile(side):
            try:
                with open(side, encoding="utf-8") as f:
                    d = json.load(f)
                ch = d.get("changes", d) if isinstance(d, dict) else d
                return {"changes": [c for c in ch if isinstance(c, dict) and "t" in c], "source": os.path.basename(side)}
            except Exception as e:
                return {"changes": [], "error": str(e)}
    fp = shutil.which("ffprobe")
    if fp:
        try:
            r = subprocess.run([fp, "-v", "error", "-print_format", "json", "-show_chapters", full], capture_output=True, text=True, timeout=20)
            ch = json.loads(r.stdout or "{}").get("chapters", [])
            out = []
            for c in ch:
                t0 = float(c.get("start_time", 0)); t1 = float(c.get("end_time", t0))
                out.append({"t": t0, "dur": max(0.0, t1 - t0), "label": (c.get("tags") or {}).get("title", "Change")})
            return {"changes": out, "source": "chapters"}
        except Exception as e:
            return {"changes": [], "error": str(e)}
    return {"changes": []}


def keyframes_for(full):
    try:
        st = os.stat(full)
    except OSError:
        return []
    key = (full, st.st_size, st.st_mtime)
    if key not in KF_CACHE:
        KF_CACHE[key] = keyframe_times(full) if os.path.splitext(full)[1].lower() in (".mp4", ".mov", ".m4v") else []
    return KF_CACHE[key]


def load_review(vid_id, create=True):
    full, path = review_path(vid_id)
    if not path:
        return None
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            d.setdefault("updated_ts", os.path.getmtime(path))
            return d
        except Exception:
            pass
    if not create:
        return None
    return {"video": os.path.basename(full), "path": full, "fps": 23.976,
            "duration": None, "updated": None, "updated_ts": time.time(), "comments": []}


def save_review(vid_id, data):
    full, path = review_path(vid_id)
    if not path:
        raise ValueError("unknown video")
    os.makedirs(REVIEWS, exist_ok=True)
    data["video"] = os.path.basename(full)
    data["path"] = full
    loaded_ts = data.get("updated_ts") or 0
    try:
        with open(path, encoding="utf-8") as f:
            disk = json.load(f)
        have = {c.get("id") for c in data.get("comments", [])}
        for c in disk.get("comments", []):
            if c.get("source") == "voice" and c.get("id") not in have and (c.get("created_ts") or 0) > loaded_ts:
                data["comments"].append(c)  # added by auto-transcribe after this page loaded; don't drop it
    except Exception:
        pass
    data["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    data["updated_ts"] = time.time()
    data["comments"].sort(key=lambda c: c.get("in", 0))
    tmp = path + ".tmp"
    with LOCK:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
        write_markdown(data, path[:-5] + ".md")
    return data


def tc(sec, fps):
    sec = max(0.0, float(sec or 0))
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    f = int(round((sec - int(sec)) * round(fps or 24)))
    return f"{h:02d}:{m:02d}:{s:02d}:{min(f, int(round(fps or 24)) - 1):02d}"


def write_markdown(data, path):
    fps = data.get("fps") or 24
    lines = [f"# Review notes: {data['video']}", "", f"Updated {data['updated']}", ""]
    for c in data["comments"]:
        box = "x" if c.get("resolved") else " "
        when = tc(c["in"], fps)
        if c.get("out") is not None:
            when += " to " + tc(c["out"], fps)
        lines.append(f"- [{box}] **{when}** {c.get('text', '').strip()}")
        if c.get("shot"):
            lines.append(f"    - screenshot (red box/arrow): {os.path.join(REVIEWS, *c['shot'].split('/'))}")
        for r in c.get("replies", []):
            lines.append(f"    - {r.get('author', '')}: {r.get('text', '').strip()}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def _local_only(self):
        """Other websites must not be able to talk to this app: only answer pages it served itself."""
        ok = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}
        origin = self.headers.get("Origin")
        if self.headers.get("Host", "") in ok and (not origin or urlparse(origin).netloc in ok) \
                and self.headers.get("Sec-Fetch-Site", "same-origin") in ("same-origin", "none"):
            return True
        self.close_connection = True
        self._send(403, {"error": "This app only answers its own page."})
        return False

    def do_GET(self):
        if self.headers.get("Sec-Fetch-Mode") != "navigate" and not self._local_only():
            return
        if self.headers.get("Host", "") not in (f"localhost:{PORT}", f"127.0.0.1:{PORT}"):
            self.close_connection = True
            return self._send(403, {"error": "This app only answers its own page."})
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "app", "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if u.path in ("/favicon.ico", "/favicon.png", "/vp-icon.png"):
            with open(os.path.join(HERE, "app", "vp-icon.png"), "rb") as f:
                return self._send(200, f.read(), "image/png")
        if u.path == "/api/videos":
            return self._send(200, list_videos())
        if u.path == "/api/transcriber":
            return self._send(200, {"ready": bool(venv_python()), "active": len(TRANSCRIBER["active"]),
                                    "queued": len(TRANSCRIBER["queued"])})
        if u.path == "/api/roots":
            return self._send(200, roots_report())
        if u.path == "/api/review":
            rv = load_review(q.get("id", [""])[0])
            return self._send(200, rv) if rv else self._send(404, {"error": "not found"})
        if u.path == "/api/keyframes":
            full = resolve(q.get("id", [""])[0])
            return self._send(200, {"keyframes": keyframes_for(full) if full else []})
        if u.path == "/video":
            return self.stream(resolve(q.get("id", [""])[0]))
        if u.path == "/api/changes":
            return self._send(200, changes_for(resolve(q.get("id", [""])[0])))
        if u.path == "/api/voice":
            return self._send(200, list_voice(q.get("id", [""])[0]))
        if u.path == "/api/info":
            return self._send(200, {"reviews": REVIEWS, "sep": os.sep, "os": platform.system(), "host": platform.node()})
        if u.path == "/shot":
            name = q.get("name", [""])[0].replace("\\", "/")
            full = os.path.join(SHOTS, os.path.basename(name))
            return self.stream(full if name and os.path.isfile(full) else None)
        if u.path == "/voicefile":
            name = os.path.basename(q.get("name", [""])[0])
            full = os.path.join(VOICE, name)
            return self.stream(full if name and os.path.isfile(full) else None)
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._local_only():
            return
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/api/review":
            n = int(self.headers.get("Content-Length", 0))
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
                for c in data.get("comments", []):
                    c.setdefault("id", uuid.uuid4().hex[:8])
                return self._send(200, save_review(q.get("id", [""])[0], data))
            except Exception as e:
                return self._send(400, {"error": str(e)})
        if u.path in ("/api/trash", "/api/reveal"):
            n = int(self.headers.get("Content-Length", 0))
            self.rfile.read(n)
            full = resolve(q.get("id", [""])[0])
            if not full:
                return self._send(404, {"error": "video not found"})
            try:
                if u.path == "/api/trash":
                    move_to_trash(full)
                else:
                    reveal(full)
                return self._send(200, {"ok": True})
            except Exception as e:
                return self._send(500, {"error": str(e)})
        if u.path in ("/api/voice/chunk", "/api/voice/map"):
            vid_id = q.get("id", [""])[0]
            session = q.get("session", [""])[0]
            full, base = voice_base(vid_id, session)
            n = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(n)
            if not base:
                return self._send(400, {"error": "bad session"})
            if u.path == "/api/voice/chunk":
                ext = q.get("ext", ["webm"])[0]
                if ext not in ("webm", "ogg", "m4a"):
                    return self._send(400, {"error": "bad ext"})
                with LOCK:
                    with open(f"{base}.rec.{ext}", "ab") as f:
                        f.write(body)
                return self._send(200, {"ok": True})
            try:
                m = json.loads(body or b"{}")
            except Exception as e:
                return self._send(400, {"error": str(e)})
            path = base + ".map.json"
            old = {}
            if os.path.exists(path):
                try:
                    with open(path, encoding="utf-8") as f:
                        old = json.load(f)
                except Exception:
                    pass
            m.update({
                "session": session, "video": os.path.basename(full), "video_path": full, "video_id": vid_id,
                "review_file": os.path.basename(review_file_for(full)),
                "recording_file": os.path.basename(base) + ".rec." + m.get("ext", "webm"),
                "transcribed": old.get("transcribed", False), "notes": old.get("notes"),
                "audio_file": old.get("audio_file"),
            })
            m["transcribe_error"] = old.get("transcribe_error")
            with LOCK:
                with open(path + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(m, f)
                os.replace(path + ".tmp", path)
            if m.get("ended") and not m.get("transcribed"):
                queue_transcribe(path)  # recording finished: transcribe it now
            return self._send(200, {"ok": True})
        if u.path == "/api/shot":
            n = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(n) if 0 < n <= 20 * 1024 * 1024 else b""
            if not resolve(q.get("id", [""])[0]) or not body.startswith(b"\xff\xd8"):
                return self._send(400, {"error": "bad shot"})
            name = re.sub(r"[^A-Za-z0-9._ -]+", "_", q.get("name", ["shot"])[0])[:150].strip(" .") or "shot"
            os.makedirs(SHOTS, exist_ok=True)
            with open(os.path.join(SHOTS, name + ".jpg"), "wb") as f:
                f.write(body)
            return self._send(200, {"file": "shots/" + name + ".jpg"})
        if u.path == "/api/voice/transcribe":
            n = int(self.headers.get("Content-Length", 0))
            self.rfile.read(n)
            full = resolve(q.get("id", [""])[0])
            if not full:
                return self._send(404, {"error": "video not found"})
            if not venv_python():
                return self._send(409, {"error": "Automatic voice notes aren't set up yet."})
            maps = pending_maps(stem_of(full) + "__")
            for mp in maps:
                update_map_error(mp)
                queue_transcribe(mp)
            return self._send(200, {"queued": len(maps)})
        self._send(404, {"error": "not found"})

    def stream(self, full):
        if not full:
            return self._send(404, {"error": "video not found"})
        size = os.path.getsize(full)
        ctype = MIME.get(os.path.splitext(full)[1].lower(), "application/octet-stream")
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                elif m.group(2):
                    start = max(0, size - int(m.group(2)))
                if start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(full, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(1024 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    os.makedirs(REVIEWS, exist_ok=True)
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    except OSError:
        print(f"Video Review is already running. Opening http://localhost:{PORT}")
        webbrowser.open(f"http://localhost:{PORT}")
        return
    url = f"http://localhost:{PORT}"
    print(f"VP Video Review running at {url}")
    if venv_python():
        waiting = pending_maps()
        print(f"  Automatic voice notes: on ({len(waiting)} voice session(s) waiting)" if waiting else "  Automatic voice notes: on")
        for mp in waiting:
            queue_transcribe(mp)
    else:
        print("  Automatic voice notes: not set up (double-click 'Set Up Voice Notes' once)")
    try:
        rep = roots_report()
        print(f"  Listing rule ({rep['mode']}): {rep['rule']}")
        for st in rep["roots"]:
            if st["ok"]:
                print(f"  [ok] {st['path']} -> {st.get('count', 0)} videos")
                for e in (st.get("errors") or [])[:5]:
                    print(f"       skipped: {e}")
            else:
                print(f"  [!!] {st['line']} -> {st['error']}")
        if rep["excluded"]:
            print("  Excluded folders (exclude.txt): " + ", ".join(rep["excluded"]))
    except Exception as e:
        print("  scan error:", e)
    print("Leave this window open while reviewing. Press Ctrl+C to stop.")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
