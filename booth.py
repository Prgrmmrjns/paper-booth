"""Record one slide at a time against the Manim animation.

From the repo root:

    .venv/bin/python booth.py episodes/threads

Then open http://127.0.0.1:8765
"""

import ast
import difflib
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).parent))
import sync_narration

ROOT = Path(__file__).resolve().parent
FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
PAGE = Path(__file__).with_name("booth.html")
PORT = int(os.environ.get("BOOTH_PORT", "8765"))
BOOT_ID = str(int(time.time() * 1000))
LOCK = threading.Lock()
_SSE_LOCK = threading.Lock()
_SSE_CLIENTS: list[queue.Queue] = []


def broadcast_event(event_type, payload=None):
    msg = (event_type, payload or {})
    with _SSE_LOCK:
        clients = list(_SSE_CLIENTS)
    for q in clients:
        try:
            q.put_nowait(msg)
        except queue.Full:
            pass

# Background music level under the narration (the sidechain dips it further while you talk).
MUSIC_VOLUME = 0.062
STING_LIFT_DB = -1.5  # keep intro/outro stings slightly below peak narration loudness
SILENCE_FILTER = (
    "silenceremove=start_periods=1:start_duration=0.04:start_threshold=-42dB:start_silence=0.06:"
    "stop_periods=-1:stop_duration=0.55:stop_threshold=-42dB:stop_silence=0.26"
)
# channel intro and outro, built in channel/ (its README); booth.json says after which slide each plays
CHANNEL = ROOT / "channel"
BUMPERS = {name: CHANNEL / f"{name}.mp4" for name in ("intro", "outro")}

EPISODE = None
VIDEO = None


def episode_config(episode):
    """Per-episode booth settings in <episode>/booth.json: face beats, parts, timing anchors."""
    path = Path(episode) / "booth.json"
    return json.loads(path.read_text()) if path.exists() else {}


def headings(record_path):
    found = re.findall(r"^##\s+(.+)$", record_path.read_text(), re.M)
    titles = []
    for head in found:
        titles.append(re.sub(r"^\d+\s*·\s*", "", head).strip())
    return titles


def sentences(text):
    return [
        s for s in re.split(
            r"(?<!\bDr\.)(?<!\bMr\.)(?<!\bMs\.)(?<!\bProf\.)(?<!\bFig\.)(?<!\be\.g\.)(?<!\bi\.e\.)(?<=[.!?])\s+",
            text.strip(),
        )
        if s
    ]


def split_even(n, k):
    return [round(i * n / k) for i in range(k + 1)]


def parts_path(episode):
    return booth_dir(episode) / "parts.json"


def beat_steps(episode, name):
    """Real length of each animation step of a beat."""
    p_map = partial_step_files(episode)
    if name in p_map:
        return durations_of(p_map[name])
    path = booth_dir(episode) / "steps.json"
    if path.exists():
        data = json.loads(path.read_text())
        if name in data:
            return data[name]
    return animation_steps(episode / "episode.py").get(name) or [1.0]


def views(episode):
    """Short views: a beat is split into sentence groups, each with its own steps."""
    rows = spans(episode)
    record = episode / "RECORD.md"
    titles = headings(record)
    bodies = sync_narration.sections(record)
    step_map = animation_steps(episode / "episode.py")
    parts_default = episode_config(episode).get("parts", {})
    path = parts_path(episode)
    cfg = json.loads(path.read_text()) if path.exists() else {}
    changed = False
    out = []
    for (name, *_), title, body in zip(rows, titles, bodies):
        sents = sentences(body)
        n_steps = len(step_map.get(name, [])) or 1
        counts = cfg.get(name)
        if not counts or sum(counts) != len(sents):
            k = max(1, min(parts_default.get(name, 1), len(sents), n_steps))
            edges = split_even(len(sents), k)
            counts = [edges[i + 1] - edges[i] for i in range(k)]
            cfg[name] = counts
            changed = True
        k = len(counts)
        step_override = cfg.get(name + "_steps")
        if (
            isinstance(step_override, list)
            and len(step_override) == k
            and sum(step_override) == n_steps
        ):
            step_edges = [0]
            for count in step_override:
                step_edges.append(step_edges[-1] + count)
        else:
            step_edges = split_even(n_steps, k)
        pos = 0
        for i, c in enumerate(counts):
            out.append({
                "id": name if k == 1 else f"{name}-{i + 1}",
                "beat": name,
                "title": title if k == 1 else f"{title} ({i + 1}/{k})",
                "text": "\n".join(sents[pos : pos + c]),
                "steps": (step_edges[i], step_edges[i + 1]),
                "part": i,
            })
            pos += c
    if changed:
        path.write_text(json.dumps(cfg) + "\n")
    return out


def save_script(episode, view_id, new_text):
    """Replace one view's sentences in RECORD.md, keeping every other view's split as it was."""
    new_sents = sentences(re.sub(r"\s+", " ", new_text))
    if not new_sents:
        return {"error": "The text is empty."}
    target = next((v for v in views(episode) if v["id"] == view_id), None)
    if target is None:
        return {"error": "Unknown slide."}
    beat = target["beat"]
    record = episode / "RECORD.md"
    raw = record.read_text()
    blocks = list(re.finditer(r"^## .+?\n\n(.+?)(?=\n## |\Z)", raw, re.S | re.M))
    index = [row[0] for row in spans(episode)].index(beat)
    block = blocks[index]
    sents = sentences(re.sub(r"\s+", " ", block.group(1)).strip())
    path = parts_path(episode)
    cfg = json.loads(path.read_text()) if path.exists() else {}
    counts = cfg.get(beat) or [len(sents)]
    part = target["part"]
    start = sum(counts[:part])
    sents[start : start + counts[part]] = new_sents
    counts[part] = len(new_sents)
    cfg[beat] = counts
    body = " ".join(sents)
    tail = "\n" if block.group(1).endswith("\n") else ""
    raw = raw[: block.start(1)] + body + tail + raw[block.end(1) :]
    record.write_text(raw)
    path.write_text(json.dumps(cfg) + "\n")
    return {"ok": True}


def render_dir(episode):
    """Manim's output folder: 1080p30 for a landscape episode, 1920p30 for a vertical Short."""
    base = episode / "media" / "videos" / "episode"
    tall = base / "1920p30"
    return tall if tall.exists() else base / "1080p30"


def video_path(episode):
    path = render_dir(episode) / "PaperClub.mp4"
    return path if path.exists() else None


def frame_size(video):
    """(width, height) of a video."""
    out = subprocess.check_output(
        [FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
         "-of", "csv=p=0:s=x", str(video)], text=True).strip()
    width, height = out.split("x")[:2]
    return int(width), int(height)


def spans_path(episode):
    return booth_dir(episode) / "spans.json"


def spans(episode):
    motion = sync_narration.motion_seconds(episode / "episode.py")
    step_map = animation_steps(episode / "episode.py")
    partials_list = render_dir(episode) / "partial_movie_files" / "PaperClub" / "partial_movie_file_list.txt"
    partial_files = []
    if partials_list.exists():
        for line in partials_list.read_text().splitlines():
            if line.startswith("file 'file:"):
                p = Path(line.split("file 'file:", 1)[1].rstrip("'"))
                if p.exists():
                    partial_files.append(p)
    partial_durs = durations_of(partial_files) if partial_files else []
    total_expected = sum(len(step_map.get(name, [])) + 1 for name in motion)
    if len(partial_durs) == total_expected:
        t = 0.0
        idx = 0
        rows = []
        steps = {}
        for name in motion:
            n_plays = len(step_map.get(name, []))
            mot = sum(partial_durs[idx : idx + n_plays])
            hold = partial_durs[idx + n_plays]
            steps[name] = [round(d, 4) for d in partial_durs[idx : idx + n_plays]]
            rows.append((name, round(t, 4), round(mot, 4), round(hold, 4)))
            t += mot + hold
            idx += n_plays + 1
        spans_path(episode).write_text(json.dumps(rows) + "\n")
        (booth_dir(episode) / "steps.json").write_text(json.dumps(steps) + "\n")
        return rows
    cached = spans_path(episode)
    if cached.exists():
        return [tuple(row) for row in json.loads(cached.read_text())]
    holds_path = episode / "timings.json"
    holds = json.loads(holds_path.read_text()) if holds_path.exists() else {}
    t = 0.0
    rows = []
    for name, mot in motion.items():
        hold = float(holds.get(name, 6))
        rows.append((name, t, mot, hold))
        t += mot + hold
    return rows


def booth_dir(episode):
    path = episode / "booth"
    path.mkdir(exist_ok=True)
    return path


def manifest_path(episode):
    return booth_dir(episode) / "takes.json"


def load_manifest(episode):
    path = manifest_path(episode)
    if not path.exists():
        return {}
    return json.loads(path.read_text())


def save_manifest(episode, data):
    manifest_path(episode).write_text(json.dumps(data, indent=2) + "\n")


def cut_clips(episode, video, rows):
    dest = episode / "clips"
    dest.mkdir(exist_ok=True)
    signature = f"v2:{video.stat().st_mtime_ns}:{video.stat().st_size}|" + ",".join(
        f"{name}:{start:.3f}:{motion:.3f}" for name, start, motion, _hold in rows
    )
    stamp = dest / "stamp.txt"
    ready = stamp.exists() and stamp.read_text() == signature
    ready = ready and all((dest / f"{name}.mp4").exists() for name, *_ in rows)
    if ready:
        return dest
    p_map = partial_step_files(episode)
    if p_map:
        for name, *_ in rows:
            listing = dest / f"{name}-parts.txt"
            listing.write_text("".join(f"file '{p.resolve()}'\n" for p in p_map[name]))
            subprocess.run(
                [FFMPEG, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", str(dest / f"{name}.mp4")],
                check=True,
            )
    else:
        parts = []
        cmd = [FFMPEG, "-y", "-i", str(video), "-filter_complex"]
        for i, (name, start, motion, _hold) in enumerate(rows):
            end = start + motion
            parts.append(
                f"[0:v]trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS[v{i}]"
            )
        cmd.append(";".join(parts))
        for i, (name, _start, _motion, _hold) in enumerate(rows):
            cmd += [
                "-map", f"[v{i}]",
                "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-an",
                str(dest / f"{name}.mp4"),
            ]
        subprocess.run(cmd, check=True)
    for name, *_ in rows:
        subprocess.run(
            [
                FFMPEG, "-y", "-sseof", "-0.08", "-i", str(dest / f"{name}.mp4"),
                "-frames:v", "1", "-update", "1", str(dest / f"{name}.jpg"),
            ],
            check=True,
        )
    stamp.write_text(signature)
    return dest


def cut_views(episode):
    """Cut a short clip for every view that is only part of a beat."""
    dest = episode / "clips"
    all_views = views(episode)
    sig_src = json.dumps([(v["id"], v["steps"]) for v in all_views])
    clip_stamps = []
    for name, *_ in spans(episode):
        f = dest / f"{name}.mp4"
        clip_stamps.append(f"{f.stat().st_mtime_ns}" if f.exists() else "0")
    signature = sig_src + "|" + ",".join(clip_stamps)
    stamp = dest / "views-stamp.txt"
    todo = [v for v in all_views if v["id"] != v["beat"]]
    if stamp.exists() and stamp.read_text() == signature and all(
        (dest / f"{v['id']}.mp4").exists() and (dest / f"{v['id']}.jpg").exists() for v in todo
    ):
        return
    for v in todo:
        beat = v["beat"]
        steps = beat_steps(episode, beat)
        source = dest / f"{beat}.mp4"
        scale = duration_of(source) / (sum(steps) or 1.0)
        a, b = v["steps"]
        start = sum(steps[:a]) * scale
        length = sum(steps[a:b]) * scale
        out = dest / f"{v['id']}.mp4"
        subprocess.run(
            [
                FFMPEG, "-y", "-loglevel", "error", "-i", str(source),
                "-vf", f"trim=start={start:.3f}:duration={length + 0.04:.3f},setpts=PTS-STARTPTS",
                "-r", "30", "-an", "-c:v", "libx264", "-preset", "veryfast",
                "-pix_fmt", "yuv420p", str(out),
            ],
            check=True,
        )
        subprocess.run(
            [
                FFMPEG, "-y", "-loglevel", "error", "-sseof", "-0.08", "-i", str(out),
                "-frames:v", "1", "-update", "1", str(dest / f"{v['id']}.jpg"),
            ],
            check=True,
        )
    stamp.write_text(signature)


def output_path(episode, preview=False):
    ep = Path(episode)
    if ep.name in ("short", "threads-short") and ep.parent.name != "episodes":
        stem = f"{ep.parent.name}_short"
    else:
        stem = ep.name
    return ep / (f"{stem}-preview.mp4" if preview else f"{stem}.mp4")


def deck(episode):
    record = episode / "RECORD.md"
    titles = headings(record)
    bodies = sync_narration.sections(record)
    rows = spans(episode)
    if len(titles) != len(rows) or len(bodies) != len(rows):
        return {
            "error": f"RECORD.md has {len(bodies)} sections and episode.py has {len(rows)} beats."
        }
    manifest = load_manifest(episode)
    ecfg = episode_config(episode)
    face_set = set(ecfg.get("face", []))
    full_set = set(ecfg.get("fullcam", []))
    silent_set = set(ecfg.get("silent", []))
    directions = ecfg.get("directions", {})
    ai_tips = ecfg.get("aiTips", {})
    beats = []
    for v in views(episode):
        name = v["id"]
        info = manifest.get(name, {})
        items = info.get("items", [])
        steps = beat_steps(episode, v["beat"])[v["steps"][0] : v["steps"][1]]
        clip_file = episode / "clips" / f"{name}.mp4"
        ver = int(clip_file.stat().st_mtime_ns // 1_000_000) if clip_file.exists() else 0  # busts browser cache immediately
        is_silent = name in silent_set or v["beat"] in silent_set
        beats.append({
            "id": name,
            "title": v["title"],
            "text": v["text"],
            "words": _word_count(v["text"]),
            "motion": sum(steps),
            "steps": steps,
            "clip": f"/clips/{name}.mp4?v={ver}" if VIDEO else None,
            "poster": f"/clips/{name}.jpg?v={ver}" if VIDEO else None,
            "takes": items,
            "selected": info.get("selected"),
            "silent": is_silent,
            "face": (v["beat"] in face_set and v["part"] == 0) or v["beat"] in full_set,
            "fullcam": v["beat"] in full_set,
            "faceNote": directions.get(name) or directions.get(v["beat"], ""),
            "aiTip": ai_tips.get(name) or ai_tips.get(v["beat"], ""),
        })
    width, height = frame_size(VIDEO) if VIDEO else (1920, 1080)
    final_exists = output_path(episode).exists()
    preview_exists = output_path(episode, preview=True).exists()
    return {
        "episode": _episode_id(episode),
        "title": _episode_title(episode),
        "format": "Short 9:16" if (width < height) else "Full 16:9",
        "beats": beats,
        "recordable": sum(1 for b in beats if not b["silent"]),
        "recorded": sum(1 for b in beats if b["selected"] and not b["silent"]),
        "video": bool(VIDEO),
        "aspect": width / height,
        "hasFinal": final_exists,
        "hasPreview": preview_exists,
        "finalUrl": f"/output/{output_path(episode).name}" if final_exists else None,
        "previewUrl": f"/output/{output_path(episode, preview=True).name}" if preview_exists else None,
    }


_DURATIONS = {}


def _probe(path):
    out = subprocess.check_output(
        [FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        text=True,
    ).strip()
    try:
        return float(out)
    except ValueError:
        # Browser webm files often carry no duration header ("N/A"): decode once and read the last timestamp.
        log = subprocess.run([FFMPEG, "-v", "error", "-stats", "-i", str(path), "-f", "null", "-"],
                             capture_output=True, text=True).stderr
        stamps = re.findall(r"time=(\d+):(\d+):([\d.]+)", log)
        if not stamps:
            raise
        h, m, sec = stamps[-1]
        return int(h) * 3600 + int(m) * 60 + float(sec)


def durations_of(paths):
    """Lengths of many files. Cached by path, mtime and size; uncached files probed in parallel."""
    paths = [Path(p) for p in paths]
    keys = []
    missing = {}
    for path in paths:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
        keys.append(key)
        if key not in _DURATIONS:
            missing[key] = path
    if missing:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=8) as pool:
            values = list(pool.map(_probe, missing.values()))
        _DURATIONS.update(zip(missing.keys(), values))
    return [_DURATIONS[key] for key in keys]


def duration_of(path):
    return durations_of([path])[0]


def fix_webm(path):
    """Chrome's MediaRecorder writes webm without a duration or seek index, so players can't seek or
    even play it through. A stream copy rewrites the header and cues; the media itself is untouched."""
    tmp = path.with_name(path.stem + ".fixing.webm")
    done = subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-fflags", "+genpts", "-i", str(path),
                           "-map", "0", "-c", "copy", str(tmp)], capture_output=True)
    if done.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
        tmp.replace(path)
        _DURATIONS.pop(str(path), None)
    elif tmp.exists():
        tmp.unlink()


def known_ids(episode):
    return {v["id"] for v in views(episode)}


def animation_steps(scene_path):
    """Ordered play and wait lengths for each beat, matching the rendered clip."""
    tree = ast.parse(scene_path.read_text())
    steps = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for fn in node.body:
            if not isinstance(fn, ast.FunctionDef) or fn.name == "construct":
                continue
            durs = []
            for stmt in fn.body:
                call = stmt.value if isinstance(stmt, ast.Expr) else None
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                    continue
                if call.func.attr == "play":
                    durs.append(sync_narration._keyword(call, "run_time", 1.0))
                elif call.func.attr == "wait" and call.args and isinstance(call.args[0], ast.Constant):
                    durs.append(float(call.args[0].value))
            steps[fn.name] = durs or [1.0]
    return steps


def _chunk_marks(script, spoken, n):
    """Where each animation step should start in the take, or None if that line was missed."""
    words = [
        word for word in sync_narration.normalize_text(script)
        if word not in sync_narration._STOP and len(word) > 1
    ]
    heard = []
    for item in spoken:
        for word in sync_narration.normalize_text(item["word"]):
            heard.append({"word": word, "start": float(item["start"])})
    tokens = [item["word"] for item in heard]
    groups = [[] for _ in range(n)]
    for index, word in enumerate(words):
        groups[min(n - 1, index * n // max(1, len(words)))].append(word)
    cursor = 0
    marks = []
    for group in groups:
        found = None
        needles = group[:5]
        if len(needles) >= 2:
            for at in range(cursor, len(tokens)):
                hits, last = sync_narration._match_at(needles, tokens, at, 14)
                if sync_narration._acceptable(needles, hits, last, at):
                    found = at
                    cursor = last + 1
                    break
        elif len(needles) == 1:
            for at in range(cursor, len(tokens)):
                if sync_narration._same(tokens[at], needles[0]):
                    found = at
                    cursor = at + 1
                    break
        marks.append(None if found is None else heard[found]["start"])
    return marks


_NUMBER_WORDS = set(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred thousand "
    "million half percent".split()
)
CUE_LEAD = 0.15  # start a step this much before its cue word, so the motion lands with the word


def _cue_words(text):
    """Content words of a phrase or transcript: no filler, no numbers (Whisper writes 16, the script sixteen)."""
    return [
        w for w in sync_narration.normalize_text(text.replace("-", " "))
        if w not in sync_narration._STOP and w not in _NUMBER_WORDS and not w.isdigit() and len(w) > 1
    ]


def _find_cue(needles, heard, cursor):
    """First place at or after `cursor` where the cue phrase is spoken. Returns (index, next_cursor) or None.

    Tolerates one misheard word: words must come in order within a short window, and most of them must match.
    """
    tokens = [h["word"] for h in heard]
    need = len(needles) if len(needles) <= 2 else max(2, (len(needles) * 2 + 2) // 3)
    for at in range(cursor, len(tokens)):
        if not any(sync_narration._same(tokens[at], n) for n in needles[:2]):
            continue
        hits, pos, last, matched = 0, at, at, []
        limit = min(len(tokens), at + len(needles) + 5)
        for needle in needles:
            probe = pos
            while probe < limit and not sync_narration._same(tokens[probe], needle):
                probe += 1
            matched.append(probe < limit)
            if probe < limit:
                hits, pos, last = hits + 1, probe + 1, probe
        # Enough words, or the phrase's first and last word with something misheard in between.
        if hits >= need or (len(needles) >= 3 and matched[0] and matched[-1]):
            return at, last + 1
    return None


def cue_marks(cues, spoken):
    """Time each animation step's cue words are spoken (None where there is no cue or it wasn't found)."""
    heard = []
    for item in spoken:
        for word in _cue_words(item["word"]):
            heard.append({"word": word, "start": float(item["start"])})
    marks, cursor = [], 0
    for cue in cues:
        needles = _cue_words(cue or "")[:6]
        hit = _find_cue(needles, heard, cursor) if needles else None
        if hit is None:
            marks.append(None)
            continue
        at, cursor = hit
        marks.append(max(0.0, heard[at]["start"] - CUE_LEAD))
    return marks


def step_starts(script, spoken, steps, audio_dur, cues=None):
    n = len(steps)
    motion = sum(steps)
    slack = max(0.0, audio_dur - motion)
    even = []
    clock = 0.0
    gap = slack / n
    for dur in steps:
        even.append(clock)
        clock += dur + gap
    if not spoken:
        return even
    if cues and len(cues) == n:
        # Each step waits for the words it illustrates (booth.json "anchors").
        marks = cue_marks(cues, spoken)
        if marks[0] is None:
            marks[0] = 0.0
        if all(mark is None for mark in marks[1:]) and n > 1 and not cues[0]:
            marks = _chunk_marks(script, spoken, n)
            marks[0] = 0.0
    else:
        if n == 1:
            return even
        marks = _chunk_marks(script, spoken, n)
        if sum(mark is not None for mark in marks) < max(2, (n + 1) // 2):
            return even
        marks[0] = 0.0
    # Fill a missed line by sharing the time until the next line that did match.
    known = [index for index, mark in enumerate(marks) if mark is not None]
    for left, right in zip(known, known[1:] + [n]):
        span_end = marks[right] if right < n else audio_dur
        span_start = marks[left]
        slots = right - left
        for offset in range(1, slots):
            marks[left + offset] = span_start + (span_end - span_start) * offset / slots
    starts = [marks[0]]
    for index, dur in enumerate(steps[:-1]):
        earliest = starts[-1] + dur
        starts.append(max(earliest, marks[index + 1]))
    return starts


def has_video(path):
    out = subprocess.check_output(
        [
            FFPROBE, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path),
        ],
        text=True,
    ).strip()
    return out.startswith("video")


def cam_path(episode):
    return booth_dir(episode) / "cam.json"


def load_cam(episode):
    """Camera window as fractions of the frame: left, top, width."""
    try:
        data = json.loads(cam_path(episode).read_text())
        return float(data["x"]), float(data["y"]), float(data["w"])
    except (OSError, ValueError, KeyError):
        return 0.700, 0.089, 0.242


def overlay_face(slide, camera, dest):
    """Put the camera take where the booth window sits."""
    x, y, w = load_cam(EPISODE)
    width, height = frame_size(slide)
    outer = int(round(width * w / 2)) * 2
    pad = max(2, int(round(outer * 12 / 464)))
    iw = outer - 2 * pad
    ih = int(round(iw * 560 / 440 / 2)) * 2
    filt = (
        f"[1:v]hflip,scale={iw}:{ih}:force_original_aspect_ratio=increase,crop={iw}:{ih},"
        f"pad={iw + 2 * pad}:{ih + 2 * pad}:{pad}:{pad}:0xFFFDF7,setsar=1[cam];"
        f"[0:v][cam]overlay={int(round(width * x))}:{int(round(height * y))}:eof_action=repeat"
    )
    subprocess.run(
        [
            FFMPEG, "-y", "-loglevel", "error",
            "-i", str(slide), "-i", str(camera),
            "-filter_complex", filt, "-an", "-r", "30",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            str(dest),
        ],
        check=True,
    )


def fullcam_clip(camera, dest, seconds):
    """A skit take as the whole picture: full frame, not mirrored (text on props stays readable), thin neon frame."""
    vf = (
        "scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,setsar=1,fps=30,"
        "tpad=stop_mode=clone:stop_duration=1,"
        "drawbox=x=0:y=0:w=iw:h=ih:color=0x22D3EE@0.85:t=6"
    )
    subprocess.run(
        [
            FFMPEG, "-y", "-loglevel", "error", "-i", str(camera),
            "-vf", vf, "-t", f"{seconds:.3f}", "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            str(dest),
        ],
        check=True,
    )


def partial_step_files(episode):
    """Exact Manim partial movie files per beat step, avoiding any cumulative timestamp drift."""
    motion = sync_narration.motion_seconds(episode / "episode.py")
    step_map = animation_steps(episode / "episode.py")
    partials_list = render_dir(episode) / "partial_movie_files" / "PaperClub" / "partial_movie_file_list.txt"
    files = []
    if partials_list.exists():
        for line in partials_list.read_text().splitlines():
            if line.startswith("file 'file:"):
                p = Path(line.split("file 'file:", 1)[1].rstrip("'"))
                if p.exists():
                    files.append(p)
    total_expected = sum(len(step_map.get(name, [])) + 1 for name in motion)
    if len(files) != total_expected:
        return {}
    out = {}
    idx = 0
    for name in motion:
        n_plays = len(step_map.get(name, []))
        out[name] = files[idx : idx + n_plays]
        idx += n_plays + 1
    return out


def pace_partials(step_files, starts, audio_dur, dest):
    """Concatenate exact Manim partial step files with tpad holds between steps."""
    durs = [duration_of(f) for f in step_files]
    total = max(audio_dur, starts[-1] + durs[-1])
    parts = []
    for index, (f, dur) in enumerate(zip(step_files, durs)):
        nxt = starts[index + 1] if index + 1 < len(starts) else total
        hold = max(0.0, nxt - (starts[index] + dur))
        part = dest.with_name(f"{dest.stem}-{index}.mp4")
        pads = []
        if index == 0 and starts[0] > 0.02:
            pads.append(f"start_mode=clone:start_duration={starts[0]:.3f}")  # hold the opening frame until the cue
        if hold > 0.02:
            pads.append(f"stop_mode=clone:stop_duration={hold:.3f}")
        vf = "tpad=" + ":".join(pads) if pads else "null"
        subprocess.run(
            [
                FFMPEG, "-y", "-loglevel", "error", "-i", str(f),
                "-vf", vf, "-r", "30", "-an",
                "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                str(part),
            ],
            check=True,
        )
        parts.append(part)
    listing = dest.with_name(dest.stem + "-steps.txt")
    listing.write_text("".join(f"file '{part.resolve()}'\n" for part in parts))
    subprocess.run(
        [FFMPEG, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", str(dest)],
        check=True,
    )


def video_dimensions(path):
    out = subprocess.check_output(
        [
            FFPROBE, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(path),
        ],
        text=True,
    ).strip()
    w, h = out.split("x", 1)
    return int(w), int(h)


def pace_clip(clip, steps, starts, audio_dur, dest, offset=0.0):
    """Play each step at normal speed, then hold until the next line of the take."""
    clip_dur = duration_of(clip)
    total = max(audio_dur, starts[-1] + steps[-1])
    cursor = offset
    parts = []
    for index, dur in enumerate(steps):
        nxt = starts[index + 1] if index + 1 < len(starts) else total
        # Include 1 extra frame so the final frame of a fade/create is fully settled before cloning.
        end_t = min(clip_dur, cursor + dur + (0.04 if index + 1 == len(steps) else 0.02))
        actual_dur = max(0.04, end_t - cursor)
        hold = max(0.0, nxt - (starts[index] + actual_dur))
        part = dest.with_name(f"{dest.stem}-{index}.mp4")
        video_filter = f"trim=start={cursor:.3f}:duration={actual_dur:.3f},setpts=PTS-STARTPTS"
        if hold > 0.02:
            video_filter += f",tpad=stop_mode=clone:stop_duration={hold:.3f}"
        subprocess.run(
            [
                FFMPEG, "-y", "-loglevel", "error", "-i", str(clip),
                "-vf", video_filter, "-r", "30", "-an",
                "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                str(part),
            ],
            check=True,
        )
        parts.append(part)
        cursor += dur
    listing = dest.with_name(dest.stem + "-steps.txt")
    listing.write_text("".join(f"file '{part.resolve()}'\n" for part in parts))
    subprocess.run(
        [FFMPEG, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", str(dest)],
        check=True,
    )


def video_dimensions(path):
    out = subprocess.check_output(
        [
            FFPROBE, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(path),
        ],
        text=True,
    ).strip()
    w, h = out.split("x", 1)
    return int(w), int(h)


def apply_ken_burns(src, dest, dur, idx=0, max_zoom=1.045):
    """Apply continuous subtle subpixel Ken Burns zoom + drift across the full beat."""
    anchors = [(0.20, 0.58), (0.34, 0.48), (0.24, 0.44), (0.32, 0.56)]
    xf, yf = anchors[idx % len(anchors)]
    w, h = video_dimensions(src)
    total_frames = max(1, int(round(max(dur, 0.1) * 30)))
    delta = max(0.005, float(max_zoom) - 1.0)
    vf = (
        f"zoompan=z='min({float(max_zoom):.4f},1+{delta:.5f}*on/{total_frames})'"
        f":x='{xf:.2f}*(iw-iw/zoom)':y='{yf:.2f}*(ih-ih/zoom)'"
        f":d=1:s={w}x{h}:fps=30"
    )
    subprocess.run(
        [
            FFMPEG, "-y", "-loglevel", "error", "-i", str(src),
            "-vf", vf, "-r", "30", "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            str(dest),
        ],
        check=True,
    )


def voice_segment_wav(src, dest, picture_dur, target_lufs=-18.0, in_args=None, fade_edges=False):
    """Normalize a speech segment to target_lufs with peak limiting and write lossless 48 kHz mono WAV."""
    measured = loudness_of(src)
    gain_db = max(-8.0, min(12.0, target_lufs - measured))
    parts = [
        f"volume={gain_db:.2f}dB",
        "alimiter=limit=0.89:attack=5:release=50:level=false",
    ]
    if fade_edges:
        parts.append(f"afade=t=in:st=0:d=0.05,afade=t=out:st={max(0.0, picture_dur - 0.08):.3f}:d=0.08")
    parts.append(f"apad=whole_dur={picture_dur:.3f},atrim=0:{picture_dur:.3f}")
    subprocess.run(
        [
            FFMPEG, "-y", "-loglevel", "error",
            *(in_args or ["-i", str(src)]), "-vn",
            "-af", ",".join(parts),
            "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "1",
            str(dest),
        ],
        check=True,
    )
    return dest


def silent_segment_wav(dest, picture_dur):
    """Generate a lossless 48 kHz mono silent WAV matching picture_dur."""
    subprocess.run(
        [
            FFMPEG, "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
            "-t", f"{picture_dur:.3f}",
            "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "1",
            str(dest),
        ],
        check=True,
    )
    return dest


def bumper_segments(work, name):
    """The channel intro or outro as a picture clip, a silent voice slot, and its music sting."""
    source = BUMPERS[name]
    seg_v, seg_a, sting = work / f"{name}.mp4", work / f"{name}.wav", work / f"{name}-sting.wav"
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-i", str(source), "-an", "-r", "30",
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(seg_v)], check=True)
    silent_segment_wav(seg_a, duration_of(seg_v))
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-i", str(source), "-vn", "-ac", "2", "-ar", "48000",
                    str(sting)], check=True)
    return seg_v, seg_a, sting, duration_of(seg_v)


def _load_font(path, size, index=0):
    from PIL import ImageFont

    try:
        return ImageFont.truetype(path, size, index=index)
    except OSError:
        return ImageFont.load_default()


def card_segments(work, idx, spec, tag="Paper Club"):
    """Render a 1920x1080 Black Lab chapter transition card and silent audio slot."""
    from PIL import Image, ImageDraw

    w, h = 1920, 1080
    img = Image.new("RGB", (w, h), "#000000")
    draw = ImageDraw.Draw(img)

    accent = spec.get("accent", "#FBBF24")
    kicker = str(spec.get("kicker", "")).strip()
    title = str(spec.get("title", "")).strip()
    subtitle = str(spec.get("subtitle", "")).strip()
    footer = str(spec.get("tag", tag)).strip()

    f_kicker = _load_font("/System/Library/Fonts/Menlo.ttc", 26, index=0)
    f_title = _load_font("/System/Library/Fonts/Avenir Next.ttc", 68, index=0)
    f_sub = _load_font("/System/Library/Fonts/Menlo.ttc", 28, index=0)
    f_tag = _load_font("/System/Library/Fonts/Menlo.ttc", 22, index=0)

    if kicker:
        kb = draw.textbbox((0, 0), kicker, font=f_kicker)
        kw, kh = kb[2] - kb[0], kb[3] - kb[1]
        pw, ph = kw + 56, kh + 30
        px0, py0 = (w - pw) // 2, 390 - ph // 2
        draw.rounded_rectangle([px0, py0, px0 + pw, py0 + ph], radius=14, fill="#0F1115", outline=accent, width=2)
        draw.text(((w - kw) // 2 - kb[0], py0 + (ph - kh) // 2 - kb[1]), kicker, font=f_kicker, fill=accent)

    if title:
        tb = draw.textbbox((0, 0), title, font=f_title)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        draw.text(((w - tw) // 2 - tb[0], 515 - th // 2 - tb[1]), title, font=f_title, fill="#F8FAFC")

    if subtitle:
        sb = draw.textbbox((0, 0), subtitle, font=f_sub)
        sw, sh = sb[2] - sb[0], sb[3] - sb[1]
        draw.text(((w - sw) // 2 - sb[0], 615 - sh // 2 - sb[1]), subtitle, font=f_sub, fill="#94A3B8")

    if footer:
        draw.text((44, 1024), footer, font=f_tag, fill="#475569")

    png = work / f"card-{idx}.png"
    seg_v = work / f"card-{idx}.mp4"
    seg_a = work / f"card-{idx}.wav"
    img.save(png)

    dur = float(spec.get("seconds", 1.8))
    fade_out = max(0.0, dur - 0.35)
    vf = f"fade=t=in:st=0:d=0.35,fade=t=out:st={fade_out:.3f}:d=0.35,setsar=1"
    subprocess.run(
        [
            FFMPEG, "-y", "-loglevel", "error",
            "-loop", "1", "-i", str(png), "-t", f"{dur:.3f}",
            "-vf", vf, "-r", "30", "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            str(seg_v),
        ],
        check=True,
    )
    picture = duration_of(seg_v)
    silent_segment_wav(seg_a, picture)
    return seg_v, seg_a, picture


def insert_segments(work, idx, episode, spec):
    """Transcode an external screen-recording clip to 1920x1080@30fps pillarboxed on black, loudness-matched."""
    src = Path(spec["file"])
    if not src.is_absolute():
        src = Path(episode) / src
    if not src.exists():
        raise FileNotFoundError(f"Insert file not found: {src}")

    start = spec.get("start")
    end = spec.get("end")
    src_dur = duration_of(src)
    t_start = float(start) if start is not None else 0.0
    t_end = float(end) if end is not None else src_dur
    dur = max(0.1, t_end - t_start)

    in_args = []
    if start is not None:
        in_args += ["-ss", f"{t_start:.3f}"]
    in_args += ["-i", str(src)]
    if end is not None:
        in_args += ["-t", f"{dur:.3f}"]

    seg_v = work / f"insert-{idx}.mp4"
    seg_a = work / f"insert-{idx}.wav"
    fade_out = max(0.0, dur - 0.25)
    vf = (
        "scale=1920:1080:force_original_aspect_ratio=decrease,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps=30,"
        f"fade=t=in:st=0:d=0.25,fade=t=out:st={fade_out:.3f}:d=0.25"
    )
    subprocess.run(
        [
            FFMPEG, "-y", "-loglevel", "error",
            *in_args, "-vf", vf, "-r", "30", "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            str(seg_v),
        ],
        check=True,
    )
    picture = duration_of(seg_v)
    voice_segment_wav(
        src,
        seg_a,
        picture,
        target_lufs=float(spec.get("target_lufs", -18.0)),
        in_args=in_args,
        fade_edges=True,
    )
    return seg_v, seg_a, picture


def loudness_master(src, dest):
    """Two-pass loudness normalisation to YouTube's level (-14 LUFS, peaks under -1.5 dBTP)."""
    target = "I=-14:TP=-1.5:LRA=11"
    probe = subprocess.run([FFMPEG, "-hide_banner", "-i", str(src), "-af", f"loudnorm={target}:print_format=json",
                            "-f", "null", "-"], capture_output=True, text=True).stderr
    m = json.loads(probe[probe.rindex("{"): probe.rindex("}") + 1])
    af = (f"loudnorm={target}:measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
          f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:offset={m['target_offset']}:"
          "linear=true,aresample=48000")
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-i", str(src), "-af", af, "-c:a", "pcm_s16le", str(dest)],
                   check=True)
    return dest


def loudness_of(path, chain="anull"):
    """Integrated loudness (LUFS) of a file, optionally after a filter chain."""
    probe = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path), "-af", f"{chain},loudnorm=print_format=json",
                            "-f", "null", "-"], capture_output=True, text=True).stderr
    try:
        val = float(json.loads(probe[probe.rindex("{"): probe.rindex("}") + 1])["input_i"])
    except (ValueError, KeyError, TypeError):
        return -20.0
    if not math.isfinite(val):
        return -20.0
    return max(-40.0, min(0.0, val))


def audio_stats(path):
    """Measure integrated LUFS and true peak dBTP via ffmpeg loudnorm."""
    probe = subprocess.run(
        [FFMPEG, "-hide_banner", "-i", str(path), "-af", "loudnorm=print_format=json", "-f", "null", "-"],
        capture_output=True,
        text=True,
    ).stderr
    lufs, tp = None, None
    try:
        m = json.loads(probe[probe.rindex("{") : probe.rindex("}") + 1])
        v_i = float(m.get("input_i", "nan"))
        v_tp = float(m.get("input_tp", "nan"))
        if math.isfinite(v_i):
            lufs = round(max(-60.0, min(0.0, v_i)), 1)
        if math.isfinite(v_tp):
            tp = round(max(-60.0, min(6.0, v_tp)), 1)
    except (ValueError, KeyError, TypeError):
        pass
    return {
        "lufs": lufs,
        "true_peak": tp,
        "clipping": bool(tp is not None and tp > -0.5),
        "too_quiet": bool(lufs is not None and lufs < -26.0),
    }


def _transcribe_take(take_path, cache_path):
    """Run sync_narration.transcribe in-process or via .venv/bin/python if mlx_whisper isn't in sys.executable."""
    try:
        return sync_narration.transcribe(take_path, cache_path)
    except ModuleNotFoundError:
        venv_py = ROOT / ".venv" / "bin" / "python"
        if not venv_py.exists():
            raise
        code = (
            "import json, sys; from pathlib import Path; "
            f"sys.path.insert(0, {str(ROOT)!r}); import sync_narration; "
            "spoken, end = sync_narration.transcribe(Path(sys.argv[1]), Path(sys.argv[2])); "
            "print(json.dumps({'spoken': spoken, 'end': end}))"
        )
        out = subprocess.check_output(
            [str(venv_py), "-c", code, str(take_path), str(cache_path)],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        data = json.loads(out.strip().splitlines()[-1])
        return data["spoken"], float(data["end"])


def analyze_take(episode, beat_id, filename, seconds=None):
    """Compute local audio stats + MLX Whisper transcript/script diff and persist on the take item."""
    take_path = booth_dir(episode) / "takes" / beat_id / filename
    if not take_path.exists():
        return None
    stats = audio_stats(take_path)
    view_match = next((v for v in views(episode) if v["id"] == beat_id), None)
    expected_text = view_match["text"] if view_match else ""

    transcript = ""
    missed_words = []
    coverage = None
    spoken_wpm = None
    pause_max = None
    try:
        cache_dir = booth_dir(episode) / "transcripts"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = cache_dir / f"{beat_id}-{Path(filename).stem}.json"
        spoken, end_t = _transcribe_take(take_path, cache_path)
        spoken_words = [w["word"].strip() for w in spoken if isinstance(w, dict) and str(w.get("word", "")).strip()]
        transcript = " ".join(spoken_words)
        dur = float(seconds or 0) or end_t or 0.0
        if dur > 0.5 and spoken_words:
            spoken_wpm = round(len(spoken_words) / (dur / 60.0))
        starts = [float(w["start"]) for w in spoken if isinstance(w, dict) and w.get("start") is not None]
        if len(starts) >= 2:
            gaps = [max(0.0, starts[i] - starts[i - 1]) for i in range(1, len(starts))]
            pause_max = round(max(gaps), 1) if gaps else 0.0
        if expected_text and spoken_words:
            exp_norm = [w for w in sync_narration.normalize_text(expected_text) if w not in sync_narration._STOP and len(w) > 2]
            spk_norm = [w for w in sync_narration.normalize_text(transcript) if w not in sync_narration._STOP and len(w) > 2]
            if exp_norm:
                matcher = difflib.SequenceMatcher(None, exp_norm, spk_norm, autojunk=False)
                matched = sum(block.size for block in matcher.get_matching_blocks())
                coverage = round(100.0 * matched / len(exp_norm))
                for tag, i1, i2, _, _ in matcher.get_opcodes():
                    if tag in ("delete", "replace"):
                        for w in exp_norm[i1:i2]:
                            if w not in missed_words:
                                missed_words.append(w)
                missed_words = missed_words[:8]
    except Exception:
        pass

    analysis = {
        **stats,
        "wpm": spoken_wpm,
        "coverage": coverage,
        "missed_words": missed_words,
        "pause_max": pause_max,
        "transcript": transcript,
    }
    with LOCK:
        manifest = load_manifest(episode)
        info = manifest.get(beat_id)
        if info:
            for item in info.get("items", []):
                if item.get("file") == filename:
                    item["analysis"] = analysis
                    break
            save_manifest(episode, manifest)
    broadcast_event("deck_updated", {"reason": "analysis", "beat": beat_id})
    return analysis


def analyze_take_async(episode, beat_id, filename, seconds=None):
    t = threading.Thread(
        target=analyze_take,
        args=(episode, beat_id, filename, seconds),
        daemon=True,
    )
    t.start()


def reload_clips(episode):
    """Re-detect rendered video and re-cut slide/view clips, then broadcast update."""
    global VIDEO
    with LOCK:
        VIDEO = video_path(episode)
        _DURATIONS.clear()
        if VIDEO:
            cut_clips(episode, VIDEO, spans(episode))
            cut_views(episode)
    broadcast_event("deck_updated", {"reason": "clips"})
    return {"ok": True, "video": str(VIDEO) if VIDEO else None, "beats": len(views(episode))}


def _manim_bin():
    venv_manim = ROOT / ".venv" / "bin" / "manim"
    if venv_manim.exists():
        return str(venv_manim)
    return os.environ.get("MANIM_BIN") or shutil.which("manim") or "manim"


def render_beat_preview(episode, beat_or_view, draft=True):
    """Render ONLY one beat (draft 480p15 or full 1080p30) directly into clips/ and hot-push via SSE."""
    t0 = time.monotonic()
    ep = Path(episode).resolve()
    all_views = views(ep)
    match = next((v for v in all_views if v["id"] == beat_or_view or v["beat"] == beat_or_view), None)
    if match is None:
        raise ValueError(f"Unknown slide or beat: {beat_or_view!r}")
    beat_name = match["beat"]

    is_short = (
        (ep / "media" / "videos" / "episode" / "1920p30").exists()
        or ep.name == "short"
        or ep.name.endswith("short")
    )
    if draft:
        w, h, fps = (480, 854, 15) if is_short else (854, 480, 15)
    else:
        w, h, fps = (1080, 1920, 30) if is_short else (1920, 1080, 30)

    bdir = booth_dir(ep)
    preview_media = bdir / "preview_media"
    wrapper = bdir / "_preview_scene.py"
    wrapper.write_text(
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        "from manim import config\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        f"spec = importlib.util.spec_from_file_location('ep_preview_mod', {str(ep / 'episode.py')!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        f"config.pixel_width = {w}\n"
        f"config.pixel_height = {h}\n"
        f"config.frame_rate = {fps}\n"
        f"config.media_dir = {str(preview_media)!r}\n"
        "class SingleBeatPreview(mod.PaperClub):\n"
        "    def construct(self):\n"
        f"        getattr(self, {beat_name!r})()\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            _manim_bin(),
            "--fps", str(fps),
            "-r", f"{w},{h}",
            "--media_dir", str(preview_media),
            str(wrapper),
            "SingleBeatPreview",
        ],
        cwd=str(ep),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise RuntimeError(f"Manim single-beat render failed (exit {proc.returncode}): {tail}")

    vid_root = preview_media / "videos" / "_preview_scene"
    rendered = vid_root / f"{h}p{fps}" / "SingleBeatPreview.mp4"
    if not rendered.exists():
        matches = sorted(vid_root.rglob("SingleBeatPreview.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not matches:
            raise RuntimeError(f"SingleBeatPreview.mp4 not found under {vid_root}")
        rendered = matches[0]

    with LOCK:
        dest = ep / "clips"
        dest.mkdir(exist_ok=True)
        out_mp4 = dest / f"{beat_name}.mp4"
        out_jpg = dest / f"{beat_name}.jpg"
        shutil.copy2(rendered, out_mp4)
        subprocess.run(
            [
                FFMPEG, "-y", "-loglevel", "error", "-sseof", "-0.08",
                "-i", str(out_mp4), "-frames:v", "1", "-update", "1", str(out_jpg),
            ],
            check=True,
        )
        _DURATIONS.clear()
        if any(v["beat"] == beat_name and v["id"] != beat_name for v in all_views):
            cut_views(ep)

    broadcast_event("deck_updated", {"reason": "clips", "beat": beat_name})
    return {
        "ok": True,
        "beat": beat_name,
        "draft": bool(draft),
        "resolution": f"{w}x{h}@{fps}",
        "seconds": round(time.monotonic() - t0, 2),
    }


def clean_take_audio(src, dest):
    """Trim dead air (>0.55s) and leading silence from audio-only takes; fall back to src if too short."""
    done = subprocess.run(
        [
            FFMPEG, "-y", "-loglevel", "error", "-i", str(src), "-vn",
            "-af", SILENCE_FILTER, "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le",
            str(dest),
        ],
        capture_output=True,
    )
    if done.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        return src
    try:
        if duration_of(dest) < 0.3:
            dest.unlink(missing_ok=True)
            return src
    except (subprocess.SubprocessError, ValueError):
        dest.unlink(missing_ok=True)
        return src
    src_st = Path(src).stat()
    os.utime(dest, (src_st.st_atime, src_st.st_mtime))
    return dest


def _resolve_music_score(score_cfg, beat_times, beat_words, stings, total_s):
    """Resolve declarative booth.json music_score cues into exact timestamps & beat-drop targets."""
    sting_map = {}
    for at, sting_path in stings or ():
        stem = Path(sting_path).stem.replace("-sting", "")
        sting_map[stem] = at

    segments = []
    for cue in score_cfg or []:
        if not isinstance(cue, dict) or not cue.get("track"):
            continue
        fb = cue.get("from_beat")
        if fb and fb not in beat_times:
            continue
        start = beat_times[fb][0] if fb else 0.0
        if cue.get("from_word") and fb and beat_words and fb in beat_words:
            m = cue_marks([cue["from_word"]], beat_words[fb])
            if m and m[0] is not None:
                start = beat_times[fb][0] + m[0]
        start += float(cue.get("from_offset", 0.0))

        us = cue.get("until_sting")
        ub = cue.get("until_beat")
        if us and us in sting_map:
            end = sting_map[us] - 0.6
        elif ub and ub in beat_times:
            end = beat_times[ub][0]
        else:
            end = total_s
        end += float(cue.get("until_offset", 0.0))
        if end <= start + 0.1:
            continue

        drop_at = None
        db = cue.get("drop_beat") or fb
        dw = cue.get("drop_word")
        if dw and db and db in beat_times and beat_words and db in beat_words:
            m = cue_marks([dw], beat_words[db])
            if m and m[0] is not None:
                drop_at = beat_times[db][0] + m[0]
        elif "drop_offset" in cue and db and db in beat_times:
            drop_at = beat_times[db][0] + float(cue["drop_offset"])

        segments.append({
            "track": cue["track"],
            "mode": cue.get("mode", "normal"),
            "start": max(0.0, start),
            "end": min(total_s, end),
            "drop_at": drop_at,
            "fade_in": float(cue.get("fade_in", 1.8)),
            "fade_out": float(cue.get("fade_out", 1.2)),
            "gain": float(cue.get("gain", 1.0)),
        })
    return segments


def mix_audio(names, voice, work, seconds, stings=(), beat_times=None, music_cues=None, beat_words=None, music_score=None):
    """Voice (cleaned and evened out) + music bed (cut on bar lines or story-scored, dipping under speech) + stings.

    Tracks come from the shared music/ folder at the project root (booth.json "music").
    `stings` is [(start time, wav)]. The bed rests during each, as they bring their own music.
    `music_score` drives story-synced beat drops (`build_scored_bed`); `music_cues` adds optional beat-level fades.
    """
    inputs = ["-i", str(voice)]
    voice_chain = (
        "highpass=f=75,"
        "equalizer=f=160:t=q:w=1.0:g=0.8,equalizer=f=3500:t=q:w=1.2:g=1.0,"
        "acompressor=threshold=-20dB:ratio=2:attack=15:release=220:knee=4:makeup=1dB,"
        "alimiter=limit=0.50:attack=5:release=60:level=false,"
        "aformat=sample_rates=48000:channel_layouts=stereo"
    )
    graph = [f"[0:a]{voice_chain},asplit=2[vox][key]"]
    mix = ["[vox]"]
    if names or music_score:
        from music_beats import build_bed, build_scored_bed

        if music_score and beat_times:
            segs = _resolve_music_score(music_score, beat_times, beat_words or {}, stings, seconds)
            bed = build_scored_bed(segs, names, seconds, work / "bed.wav") if segs else build_bed(names, seconds, work / "bed.wav")
        else:
            segs = []
            bed = build_bed(names, seconds, work / "bed.wav")
        inputs += ["-i", str(bed)]
        level = f"volume={MUSIC_VOLUME}"
        for at, sting in stings:
            s0, s1 = at, at + duration_of(sting)
            # down over the beat before the sting, silent during it, smooth 3.5 s swell back up after it
            ramp = (f"if(lt(t,{s0 - 0.8:.3f}),1,if(lt(t,{s0:.3f}),({s0:.3f}-t)/0.8,"
                    f"if(lt(t,{s1:.3f}),0,if(lt(t,{s1 + 3.5:.3f}),(t-{s1:.3f})/3.5,1))))")
            level += f",volume='{ramp}':eval=frame"
        start_fade = 0.2 if segs else 4.5
        if not segs and beat_times and music_cues:
            for beat_id, cue in music_cues.items():
                if beat_id not in beat_times or not isinstance(cue, dict):
                    continue
                t0, t1 = beat_times[beat_id]
                if t0 < 0.1 and "fade_in" in cue:
                    start_fade = float(cue["fade_in"])
                # Dramatic beat-entry drop + fade-in swell
                drop = float(cue.get("drop", 0.0))
                fade_in = float(cue.get("fade_in", 0.0))
                if t0 >= 0.1 and (drop > 0 or fade_in > 0):
                    d_pre = max(0.0, t0 - 0.5)
                    d_end = t0 + drop
                    f_end = d_end + max(fade_in, 0.5)
                    expr = (
                        f"if(lt(t,{d_pre:.3f}),1,"
                        f"if(lt(t,{t0:.3f}),({t0:.3f}-t)/{max(t0 - d_pre, 0.05):.3f},"
                        f"if(lt(t,{d_end:.3f}),0,"
                        f"if(lt(t,{f_end:.3f}),(t-{d_end:.3f})/{max(f_end - d_end, 0.05):.3f},1))))"
                    )
                    level += f",volume='{expr}':eval=frame"
                # Beat-level gain shift (e.g. subtle drop on serious slides or lift on climax)
                gain = float(cue.get("gain", 1.0))
                if abs(gain - 1.0) > 1e-3:
                    rmp = float(cue.get("ramp", 1.5))
                    r_in0, r_in1 = t0, min(t1, t0 + rmp)
                    r_out0, r_out1 = max(r_in1, t1 - rmp), t1
                    expr = (
                        f"if(lt(t,{r_in0:.3f}),1,"
                        f"if(lt(t,{r_in1:.3f}),1+({gain - 1.0:.3f})*(t-{r_in0:.3f})/{max(r_in1 - r_in0, 0.05):.3f},"
                        f"if(lt(t,{r_out0:.3f}),{gain:.3f},"
                        f"if(lt(t,{r_out1:.3f}),{gain:.3f}+({1.0 - gain:.3f})*(t-{r_out0:.3f})/{max(r_out1 - r_out0, 0.05):.3f},1))))"
                    )
                    level += f",volume='{expr}':eval=frame"
                # Dramatic swell at the end of a beat (e.g. building into the intro sting)
                swell_end = float(cue.get("swell_end", 0.0))
                swell_gain = float(cue.get("swell_gain", 1.0))
                if swell_end > 0 and abs(swell_gain - 1.0) > 1e-3:
                    sw0 = max(t0, t1 - swell_end)
                    sw_out = t1 + 0.4
                    expr = (
                        f"if(lt(t,{sw0:.3f}),1,"
                        f"if(lt(t,{t1:.3f}),1+({swell_gain - 1.0:.3f})*(t-{sw0:.3f})/{max(t1 - sw0, 0.05):.3f},"
                        f"if(lt(t,{sw_out:.3f}),{swell_gain:.3f}+({1.0 - swell_gain:.3f})*(t-{t1:.3f})/0.4,1)))"
                    )
                    level += f",volume='{expr}':eval=frame"
        graph.append(
            f"[1:a]aformat=sample_rates=48000:channel_layouts=stereo,{level},afade=t=in:st=0:d={start_fade:.2f},"
            f"afade=t=out:st={max(0.0, seconds - 6):.3f}:d=6[bedlow]"
        )
        graph.append("[bedlow][key]sidechaincompress=threshold=0.02:ratio=2.0:attack=120:release=650[duck]")
        mix.append("[duck]")
    else:
        graph.append("[key]anullsink")
    for k, (at, sting) in enumerate(stings):
        n = len(inputs) // 2
        inputs += ["-i", str(sting)]
        ms = int(round(at * 1000))
        gain = loudness_of(voice, voice_chain) + STING_LIFT_DB - loudness_of(sting)
        graph.append(f"[{n}:a]aformat=sample_rates=48000:channel_layouts=stereo,volume={gain:.2f}dB,"
                     f"alimiter=limit=0.52:attack=5:release=60:level=false,adelay={ms}|{ms},apad[sting{k}]")
        mix.append(f"[sting{k}]")
    graph.append("".join(mix) + f"amix=inputs={len(mix)}:duration=first:normalize=0[out]")
    mixed = work / "mix.wav"
    subprocess.run(
        [FFMPEG, "-y", "-loglevel", "error", *inputs, "-t", f"{seconds:.3f}", "-filter_complex", ";".join(graph),
         "-map", "[out]", "-c:a", "pcm_s16le", str(mixed)],
        check=True,
    )
    return loudness_master(mixed, work / "master.wav")


def assemble(episode, preview=False):
    if VIDEO is None:
        return {"error": "Render the Manim episode first."}
    manifest = load_manifest(episode)
    config = episode_config(episode)
    silent_set = set(config.get("silent", []))
    all_views = views(episode)
    missing = [
        v["id"] for v in all_views
        if not manifest.get(v["id"], {}).get("selected")
        and v["id"] not in silent_set
        and v["beat"] not in silent_set
    ]
    if preview:
        # Only the slides recorded so far (plus silent transitions between them).
        all_views = [v for v in all_views if v["id"] not in missing]
        if not all_views:
            return {"error": "Nothing recorded yet."}
    elif missing:
        return {"error": "Still missing a take on: " + ", ".join(missing)}
    work = booth_dir(episode) / "build"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir()
    clips = episode / "clips"
    p_map = partial_step_files(episode)
    vlist = work / "video.txt"
    alist = work / "audio.txt"
    vlines = []
    alines = []
    stings = []
    beat_times = {}
    beat_words = {}
    clock = 0.0
    inserts = config.get("inserts", [])
    insert_idx = 0

    def _append_after(view_name):
        nonlocal clock, insert_idx
        for bumper, source in BUMPERS.items():
            if view_name == config.get(bumper, {}).get("after") and source.exists():
                seg_v, seg_a, sting, length = bumper_segments(work, bumper)
                vlines.append(f"file '{seg_v}'")
                alines.append(f"file '{seg_a}'")
                stings.append((clock, sting))
                clock += length
        for item in inserts:
            if item.get("after") == view_name:
                if "card" in item:
                    seg_v, seg_a, length = card_segments(
                        work,
                        insert_idx,
                        item["card"],
                        tag=f"Paper Club · {Path(episode).name.capitalize()}",
                    )
                elif "file" in item:
                    seg_v, seg_a, length = insert_segments(work, insert_idx, episode, item)
                else:
                    continue
                vlines.append(f"file '{seg_v}'")
                alines.append(f"file '{seg_a}'")
                clock += length
                insert_idx += 1

    for view_idx, view in enumerate(all_views):
        name = view["id"]
        beat = view["beat"]
        a, b = view["steps"]
        chosen = manifest.get(name, {}).get("selected")
        if not chosen and (name in silent_set or beat in silent_set):
            src_clip = clips / f"{name}.mp4"
            if not src_clip.exists():
                src_clip = clips / f"{beat}.mp4"
            picture = duration_of(src_clip)
            paced = work / f"{name}.mp4"
            subprocess.run(
                [FFMPEG, "-y", "-loglevel", "error", "-i", str(src_clip),
                 "-r", "30", "-an", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(paced)],
                check=True,
            )
            aac = work / f"{name}.wav"
            subprocess.run(
                [FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
                 "-t", f"{picture:.3f}", "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "1", str(aac)],
                check=True,
            )
            vlines.append(f"file '{paced}'")
            alines.append(f"file '{aac}'")
            beat_times[name] = (clock, clock + picture)
            clock += picture
            continue
        audio = booth_dir(episode) / "takes" / name / chosen
        audio_is_cam = has_video(audio)
        if audio_is_cam and beat in set(config.get("fullcam", [])):
            # Skit: the camera take is the whole picture.
            padded = work / f"{name}-full.mp4"
            fullcam_clip(audio, padded, duration_of(audio))
            aac = work / f"{name}.wav"
            picture = duration_of(padded)
            voice_segment_wav(audio, aac, picture)
            vlines.append(f"file '{padded}'")
            alines.append(f"file '{aac}'")
            beat_times[name] = (clock, clock + picture)
            clock += picture
            _append_after(name)
            continue
        trim_silence = config.get("trim_silence", True) and not audio_is_cam
        narration = clean_take_audio(audio, work / f"{name}-clean.wav") if trim_silence else audio
        spoken_dur = duration_of(narration)
        clip = clips / f"{beat}.mp4"
        all_steps = beat_steps(episode, beat)
        if beat in p_map:
            steps = all_steps[a:b]
            offset = 0.0
        else:
            scale = duration_of(clip) / (sum(all_steps) or 1.0)
            steps = [dur * scale for dur in all_steps[a:b]]
            offset = sum(all_steps[:a]) * scale
        try:
            transcript_cache = audio.with_suffix(".clean.json" if narration != audio else ".json")
            words, _end = sync_narration.transcribe(narration, transcript_cache)
        except (SystemExit, Exception):
            words = []
        beat_words[name] = words
        cues = episode_config(episode).get("anchors", {}).get(name)
        starts = step_starts(view["text"], words, steps, spoken_dur, cues)
        length = max(spoken_dur, starts[-1] + steps[-1])
        paced = work / f"{name}.mp4"
        if beat in p_map:
            pace_partials(p_map[beat][a:b], starts, length, paced)
        else:
            pace_clip(clip, steps, starts, length, paced, offset)
        kb_cfg = config.get("ken_burns", False)
        if kb_cfg:
            kb_max = float(kb_cfg) if isinstance(kb_cfg, (int, float)) and not isinstance(kb_cfg, bool) else 1.045
            kb_paced = work / f"{name}-kb.mp4"
            apply_ken_burns(paced, kb_paced, length, idx=view_idx, max_zoom=kb_max)
            paced = kb_paced
        padded = paced
        if audio_is_cam:
            padded = work / f"{name}-face.mp4"
            overlay_face(paced, audio, padded)
        aac = work / f"{name}.wav"
        picture = duration_of(padded)
        voice_segment_wav(narration, aac, picture)
        vlines.append(f"file '{padded}'")
        alines.append(f"file '{aac}'")
        beat_times[name] = (clock, clock + picture)
        clock += picture
        _append_after(name)
    vlist.write_text("\n".join(vlines) + "\n")
    alist.write_text("\n".join(alines) + "\n")
    silent = work / "silent.mp4"
    voice = work / "voice.wav"
    subprocess.run(
        [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", str(vlist), "-c", "copy", str(silent)],
        check=True,
    )
    subprocess.run(
        [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", str(alist), "-c:a", "pcm_s16le", str(voice)],
        check=True,
    )
    dest = output_path(episode, preview=preview)
    tracks = episode_config(episode).get("music") or []
    music_cues = episode_config(episode).get("music_cues") or {}
    music_score = episode_config(episode).get("music_score") or []
    audio = mix_audio(
        tracks, voice, work, duration_of(silent), stings,
        beat_times=beat_times, music_cues=music_cues, beat_words=beat_words, music_score=music_score,
    )
    subprocess.run(
        [
            FFMPEG, "-y", "-i", str(silent), "-i", str(audio),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "256k", "-shortest",
            str(dest),
        ],
        check=True,
    )
    return {"path": str(dest)}


def _episode_id(ep_path):
    return str(Path(ep_path).resolve().relative_to((ROOT / "episodes").resolve())).replace("\\", "/")


def _word_count(text):
    return len(re.findall(r"[A-Za-z0-9']+", text or ""))


def _humanize_slug(slug):
    words = [w for w in re.split(r"[-_]+", slug.strip()) if w]
    norms = {
        "ai": "AI",
        "cellgemma": "CellGemma",
        "threads": "THREADS",
        "coscientist": "Co-Scientist",
    }
    return " ".join(norms.get(w.lower(), w.capitalize()) for w in words)


def _episode_title(ep_path):
    ep = Path(ep_path).resolve()
    cfg_title = episode_config(ep).get("title")
    if cfg_title:
        return str(cfg_title).strip()
    eps_dir = (ROOT / "episodes").resolve()
    is_nested = ep.parent.resolve() != eps_dir
    if is_nested and ep.name in ("short", "threads-short"):
        return f"{_episode_title(ep.parent)} · Short"
    yt = ep / "YOUTUBE.md"
    if yt.exists():
        raw = yt.read_text(encoding="utf-8", errors="ignore")
        candidate = ""
        m = re.search(r"^#\s+YouTube Packaging\s+[—-]\s+Episode\s+\d+:\s*(.+)$", raw, re.M)
        if m:
            candidate = m.group(1).strip()
        else:
            m = re.search(r"^##\s+Title\s*\n+\s*(.+)$", raw, re.M)
            if m:
                candidate = m.group(1).strip()
            else:
                m = re.search(r"^#\s+(.+)$", raw, re.M)
                if m:
                    candidate = m.group(1).strip()
        if candidate:
            candidate = re.sub(r"\s*:\s*upload$", "", candidate, flags=re.I)
            candidate = re.sub(r"\s*\(new version\)\s*", " ", candidate, flags=re.I).strip()
            if 0 < len(candidate) <= 42:
                return candidate
    return _humanize_slug(ep.name)


def _episode_thumb_path(ep_path):
    ep = Path(ep_path).resolve()
    eps_dir = (ROOT / "episodes").resolve()
    for name in ("thumbnail.jpg", "thumbnail.png", "thumbnail.webp"):
        p = ep / name
        if p.exists():
            return p
    hook_jpg = ep / "clips" / "hook.jpg"
    if hook_jpg.exists():
        return hook_jpg
    clips_dir = ep / "clips"
    if clips_dir.is_dir():
        jpgs = sorted(clips_dir.glob("*.jpg"))
        if jpgs:
            return jpgs[0]
    if ep.parent.resolve() != eps_dir:
        for name in ("thumbnail.jpg", "thumbnail.png", "thumbnail.webp"):
            p = ep.parent / name
            if p.exists():
                return p
    return None


def list_episodes():
    """All episodes and nested Shorts under episodes/ that have a RECORD.md, newest first."""
    eps_dir = (ROOT / "episodes").resolve()
    out = []
    if not eps_dir.exists():
        return out
    dirs = []
    for p in eps_dir.iterdir():
        if not p.is_dir():
            continue
        if (p / "RECORD.md").exists():
            dirs.append(p)
        for sub in p.iterdir():
            if sub.is_dir() and (sub / "RECORD.md").exists():
                dirs.append(sub)
    dirs.sort(key=lambda p: (p / "RECORD.md").stat().st_mtime, reverse=True)
    for p in dirs:
        ep_id = _episode_id(p)
        manifest = load_manifest(p)
        ecfg = episode_config(p)
        silent_set = set(ecfg.get("silent", []))
        all_views = views(p)
        recorded = sum(1 for v in all_views if manifest.get(v["id"], {}).get("selected"))
        recordable = sum(1 for v in all_views if v["id"] not in silent_set and v["beat"] not in silent_set)
        is_short = (p / "media" / "videos" / "episode" / "1920p30").exists() or p.name == "short" or p.name.endswith("short")
        thumb = _episode_thumb_path(p)
        words = sum(_word_count(v["text"]) for v in all_views)
        hook_raw = re.sub(r"\s+", " ", all_views[0]["text"]).strip() if all_views else ""
        if len(hook_raw) > 135:
            hook_preview = hook_raw[:135].rsplit(" ", 1)[0].rstrip(",;:") + "…"
        else:
            hook_preview = hook_raw
        out.append({
            "id": ep_id,
            "title": _episode_title(p),
            "paper_group": p.parent.name if p.parent.resolve() != eps_dir else p.name,
            "kind": "short" if is_short else "full",
            "format": "Short 9:16" if is_short else "Full 16:9",
            "recorded": recorded,
            "recordable": recordable,
            "silent": len(all_views) - recordable,
            "total": len(all_views),
            "has_mp4": output_path(p).exists(),
            "has_preview": output_path(p, preview=True).exists(),
            "has_video": video_path(p) is not None,
            "has_thumb": thumb is not None,
            "thumb": f"/api/thumb?episode={ep_id}&v={int(thumb.stat().st_mtime)}" if thumb else None,
            "words": words,
            "est_seconds": round(words / 2.58),
            "hook_preview": hook_preview,
            "updated": int((p / "RECORD.md").stat().st_mtime),
        })
    return out


def switch_episode(name):
    """Hot-switch the active Paper Booth episode without restarting the server."""
    global EPISODE, VIDEO
    eps_root = (ROOT / "episodes").resolve()
    target = (eps_root / str(name).strip()).resolve()
    if eps_root not in target.parents or not target.is_dir() or not (target / "RECORD.md").exists():
        return {"error": f"Episode '{name}' not found."}
    with LOCK:
        EPISODE = target
        VIDEO = video_path(target)
        if VIDEO:
            clips_dir = target / "clips"
            vid_mtime = VIDEO.stat().st_mtime
            need_cut = not clips_dir.exists() or any(
                not (clips_dir / f"{v['id']}.mp4").exists()
                or (clips_dir / f"{v['id']}.mp4").stat().st_mtime < vid_mtime
                for v in views(target)
            )
            if need_cut:
                cut_clips(target, VIDEO, spans(target))
                cut_views(target)
        data = deck(target)
    broadcast_event("deck_updated", {"reason": "episode", "episode": _episode_id(target)})
    return data


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_json(self, payload, status=200):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_cors_headers()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def serve_file(self, path, content_type):
        if not path.exists():
            self.send_error(404)
            return
        size = path.stat().st_size
        start, end = 0, size - 1
        status = 200
        range_header = self.headers.get("Range")
        if range_header:
            match = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if match:
                if match.group(1):
                    start = int(match.group(1))
                if match.group(2):
                    end = int(match.group(2))
                end = min(end, size - 1)
                status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with path.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining:
                    chunk = handle.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            raw = PAGE.read_bytes()
            self.send_response(200)
            self.send_cors_headers()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if parsed.path == "/api/deck":
            self.send_json(deck(EPISODE))
            return
        if parsed.path == "/api/episodes":
            self.send_json({"active": _episode_id(EPISODE), "episodes": list_episodes()})
            return
        if parsed.path == "/api/thumb":
            ep_id = (parse_qs(parsed.query).get("episode") or [""])[0].strip()
            eps_root = (ROOT / "episodes").resolve()
            target = (eps_root / ep_id).resolve() if ep_id else eps_root
            if eps_root not in target.parents or not target.is_dir():
                self.send_error(404)
                return
            thumb = _episode_thumb_path(target)
            if thumb is None:
                self.send_error(404)
                return
            ext = thumb.suffix.lower()
            mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
            self.serve_file(thumb, mime)
            return
        if parsed.path == "/api/events":
            self.send_response(200)
            self.send_cors_headers()
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q: queue.Queue = queue.Queue(maxsize=32)
            with _SSE_LOCK:
                _SSE_CLIENTS.append(q)
            try:
                self.wfile.write(b": connected\n\n")
                hello = json.dumps({"bootId": BOOT_ID, "htmlMtime": int(PAGE.stat().st_mtime_ns)})
                self.wfile.write(f"event: hello\ndata: {hello}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        event_type, payload = q.get(timeout=20.0)
                        frame = f"event: {event_type}\ndata: {json.dumps(payload)}\n\n".encode("utf-8")
                        self.wfile.write(frame)
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                with _SSE_LOCK:
                    if q in _SSE_CLIENTS:
                        _SSE_CLIENTS.remove(q)
            return
        if parsed.path == "/api/cam":
            x, y, w = load_cam(EPISODE)
            self.send_json({"x": x, "y": y, "w": w})
            return
        if parsed.path.startswith("/clips/"):
            name = Path(parsed.path).name
            kind = "video/mp4" if name.endswith(".mp4") else "image/jpeg"
            self.serve_file(EPISODE / "clips" / name, kind)
            return
        if parsed.path.startswith("/takes/"):
            parts = parsed.path.split("/")
            if len(parts) != 4:
                self.send_error(404)
                return
            beat_id, fname = parts[2], parts[3]
            info = load_manifest(EPISODE).get(beat_id, {})
            item = next((it for it in info.get("items", []) if it.get("file") == fname), None)
            mime = "video/webm" if (item and item.get("camera")) else "audio/webm"
            self.serve_file(booth_dir(EPISODE) / "takes" / beat_id / fname, mime)
            return
        if parsed.path.startswith("/output/"):
            name = Path(parsed.path).name
            allowed = {output_path(EPISODE).name, output_path(EPISODE, preview=True).name}
            if name not in allowed:
                self.send_error(404)
                return
            self.serve_file(EPISODE / name, "video/mp4")
            return
        self.send_error(404)

    def do_POST(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            if parsed.path == "/api/takes":
                self.save_take(query)
                return
            if parsed.path == "/api/select":
                self.select_take()
                return
            if parsed.path == "/api/cam":
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                keep = {k: float(body[k]) for k in ("x", "y", "w")}
                cam_path(EPISODE).write_text(json.dumps(keep))
                self.send_json({"ok": True})
                return
            if parsed.path == "/api/script":
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                with LOCK:
                    result = save_script(EPISODE, body.get("beat", ""), body.get("text", ""))
                if "ok" in result:
                    broadcast_event("deck_updated", {"reason": "script", "beat": body.get("beat", "")})
                self.send_json(result, 200 if "ok" in result else 400)
                return
            if parsed.path == "/api/reload":
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length > 0 else b""
                body = json.loads(raw_body) if raw_body.strip() else {}
                beat_req = str(body.get("beat") or "").strip()
                if beat_req:
                    result = render_beat_preview(EPISODE, beat_req, draft=bool(body.get("draft", True)))
                else:
                    result = reload_clips(EPISODE)
                self.send_json(result)
                return
            if parsed.path == "/api/episode":
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                result = switch_episode(body.get("episode", ""))
                self.send_json(result, 400 if "error" in result else 200)
                return
            if parsed.path == "/api/notify":
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                broadcast_event(body.get("event", "deck_updated"), body.get("payload") or {})
                self.send_json({"ok": True})
                return
            if parsed.path == "/api/analyze":
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                beat_id = body.get("beat", "")
                manifest = load_manifest(EPISODE)
                info = manifest.get(beat_id, {})
                sel = info.get("selected")
                if not sel:
                    self.send_json({"error": "No take selected for slide."}, 400)
                    return
                item = next((it for it in info.get("items", []) if it.get("file") == sel), {})
                res = analyze_take(EPISODE, beat_id, sel, item.get("seconds"))
                self.send_json({"ok": True, "analysis": res})
                return
            if parsed.path == "/api/build":
                with LOCK:
                    result = assemble(EPISODE, preview=(query.get("preview") or ["0"])[0] == "1")
                status = 200 if "path" in result else 400
                self.send_json(result, status)
                return
        except subprocess.CalledProcessError as exc:
            traceback.print_exc(file=sys.stderr)
            self.send_json({"error": f"ffmpeg failed ({exc.returncode})"}, 500)
            return
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            self.send_json({"error": f"{type(exc).__name__}: {exc}"}, 500)
            return
        self.send_error(404)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        beat = (query.get("beat") or [""])[0]
        name = (query.get("file") or [""])[0]
        if beat not in known_ids(EPISODE) or "/" in name or not name.endswith(".webm"):
            self.send_json({"error": "Unknown take."}, 400)
            return
        with LOCK:
            manifest = load_manifest(EPISODE)
            info = manifest.get(beat, {"items": []})
            info["items"] = [item for item in info.get("items", []) if item["file"] != name]
            if info.get("selected") == name:
                info["selected"] = info["items"][-1]["file"] if info["items"] else None
            manifest[beat] = info
            save_manifest(EPISODE, manifest)
            path = booth_dir(EPISODE) / "takes" / beat / name
            if path.exists():
                trash_dir = booth_dir(EPISODE) / "takes" / ".trash" / beat
                trash_dir.mkdir(parents=True, exist_ok=True)
                path.rename(trash_dir / f"{int(time.time())}_{name}")
        self.send_json({"ok": True})

    def save_take(self, query):
        beat = (query.get("beat") or [""])[0]
        if beat not in known_ids(EPISODE):
            self.send_json({"error": "Unknown slide."}, 400)
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        if not raw:
            self.send_json({"error": "Empty recording."}, 400)
            return
        seconds = float((query.get("seconds") or ["0"])[0])
        folder = booth_dir(EPISODE) / "takes" / beat
        folder.mkdir(parents=True, exist_ok=True)
        camera = (query.get("camera") or ["0"])[0] == "1"
        with LOCK:
            manifest = load_manifest(EPISODE)
            for old in folder.iterdir():
                if old.is_file():
                    old.unlink(missing_ok=True)
            filename = "001.webm"
            take_path = folder / filename
            take_path.write_bytes(raw)
            fix_webm(take_path)
            manifest[beat] = {
                "items": [{
                    "file": filename,
                    "n": 1,
                    "seconds": round(seconds, 2),
                    "camera": camera,
                }],
                "selected": filename,
            }
            save_manifest(EPISODE, manifest)
        analyze_take_async(EPISODE, beat, filename, seconds)
        broadcast_event("deck_updated", {"reason": "take", "beat": beat})
        self.send_json({"file": filename, "n": 1})

    def select_take(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        beat = body.get("beat", "")
        name = body.get("file", "")
        if beat not in known_ids(EPISODE):
            self.send_json({"error": "Unknown slide."}, 400)
            return
        with LOCK:
            manifest = load_manifest(EPISODE)
            info = manifest.get(beat, {"items": []})
            if not any(item["file"] == name for item in info.get("items", [])):
                self.send_json({"error": "That take is not on this slide."}, 400)
                return
            info["selected"] = name
            manifest[beat] = info
            save_manifest(EPISODE, manifest)
        self.send_json({"ok": True})


def main():
    global EPISODE, VIDEO
    if len(sys.argv) > 1:
        episode = Path(sys.argv[1])
        if not episode.is_absolute():
            episode = (Path.cwd() / episode).resolve()
    else:
        eps = list_episodes()
        episode = ROOT / "episodes" / (eps[0]["id"] if eps else "cellgemma")
    EPISODE = episode
    VIDEO = video_path(episode)
    if VIDEO:
        print("Cutting one clip per slide…", flush=True)
        cut_clips(episode, VIDEO, spans(episode))
        cut_views(episode)
    else:
        print("No rendered video yet. The script still loads; animations will be missing.", flush=True)
    ThreadingHTTPServer.allow_reuse_address = True
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as exc:
        print(
            f"Port {PORT} is already in use ({exc}). "
            f"Another Paper Booth may be running at http://127.0.0.1:{PORT} — "
            f"stop it first, or run with BOOTH_PORT=8766.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    print(f"Booth  http://127.0.0.1:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
