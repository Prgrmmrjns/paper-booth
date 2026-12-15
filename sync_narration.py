"""Text helpers for the booth: read RECORD.md sections, transcribe a take, match words."""

import ast
import json
import re
from pathlib import Path

WHISPER_REPO = "mlx-community/whisper-small-mlx"


def sections(record_path):
    text = record_path.read_text()
    found = re.findall(r"^## .+?\n\n(.+?)(?=\n## |\Z)", text, re.S | re.M)
    return [re.sub(r"\s+", " ", block).strip() for block in found]


_SWAPS = (
    ("here's", "here is"),
    ("there's", "there is"),
    ("that's", "that is"),
    ("it's", "it is"),
    ("let's", "let us"),
    ("what's", "what is"),
    ("don't", "do not"),
    ("doesn't", "does not"),
    ("isn't", "is not"),
    ("i'm", "i am"),
    ("we're", "we are"),
    ("they're", "they are"),
    ("you're", "you are"),
    ("can't", "cannot"),
    ("didn't", "did not"),
)
_STOP = {"a", "an", "the", "of", "and", "to", "is", "it", "that", "this", "you", "we", "in", "on", "for", "with", "be"}


def words_of(text):
    return re.findall(r"[a-z0-9']+", text.lower())


def normalize_text(text):
    text = text.lower()
    for src, dst in _SWAPS:
        text = text.replace(src, dst)
    return words_of(text)


def motion_seconds(scene_path):
    tree = ast.parse(scene_path.read_text())
    motion = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for fn in node.body:
            if not isinstance(fn, ast.FunctionDef) or fn.name == "construct":
                continue
            total = 0.0
            for call in ast.walk(fn):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                    continue
                if call.func.attr == "play":
                    total += _keyword(call, "run_time", 1.0)
                elif call.func.attr == "wait" and call.args and isinstance(call.args[0], ast.Constant):
                    total += float(call.args[0].value)
            motion[fn.name] = round(total, 3)
    return motion


def _keyword(call, name, default):
    for kw in call.keywords:
        if kw.arg == name and isinstance(kw.value, ast.Constant):
            return float(kw.value.value)
    return default


def _same(a, b):
    if a == b:
        return True
    if len(a) > 2 and a.endswith("s") and a[:-1] == b:
        return True
    if len(b) > 2 and b.endswith("s") and b[:-1] == a:
        return True
    return False


def _match_at(needles, tokens, i, window):
    """Hits for a phrase that starts on this token. Returns (hits, last_index)."""
    if i >= len(tokens) or not _same(needles[0], tokens[i]):
        return 0, i
    hits, last, pos = 1, i, i + 1
    limit = min(len(tokens), i + window)
    for needle in needles[1:]:
        while pos < limit and not _same(tokens[pos], needle):
            pos += 1
        if pos >= limit:
            break
        hits += 1
        last = pos
        pos += 1
    return hits, last


def _acceptable(needles, hits, last, i):
    if hits >= 3:
        return True
    if hits < 2:
        return False
    # Two words only count when they are a short distinctive phrase ("my verdict").
    long = max(len(needles[k]) for k in range(hits))
    score = sum(len(needles[k]) for k in range(hits))
    return long >= 6 and score >= 8 and (last - i) <= 3


def transcribe(audio, cache):
    if cache.exists() and cache.stat().st_mtime >= Path(audio).stat().st_mtime:
        saved = json.loads(cache.read_text())
        return saved["spoken"], float(saved["end"])
    import mlx_whisper

    result = mlx_whisper.transcribe(
        str(audio),
        path_or_hf_repo=WHISPER_REPO,
        word_timestamps=True,
    )
    spoken = []
    for segment in result.get("segments", []):
        for item in segment.get("words") or []:
            raw = (item.get("word") or "").strip()
            if not raw:
                continue
            spoken.append({"word": raw, "start": float(item["start"])})
    if not spoken:
        raise SystemExit("The recording transcribed to no words.")
    end = float(result["segments"][-1].get("end", spoken[-1]["start"]))
    cache.write_text(json.dumps({"spoken": spoken, "end": end}) + "\n")
    return spoken, end
