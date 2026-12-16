"""Beat grids for the tracks in music/, and a beat-aligned music bed for an episode.

Grids are cached in music/beats.json (keyed by file name and size).
"""
import json
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "music" / "beats.json"
BED_RMS = 0.1  # every track is levelled to the same loudness (about -20 dBFS RMS) before mixing


def beat_grid(path):
    """Tempo, beat length, first downbeat and every bar line of a track (seconds)."""
    path = Path(path)
    key = f"{path.name}:{path.stat().st_size}"
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    if key in cache:
        return cache[key]
    import librosa

    y, sr = librosa.load(str(path), sr=22050, mono=True)
    _tempo, beats = librosa.beat.beat_track(y=y, sr=sr, units="time")
    per_bar = 8 if np.median(np.diff(beats)) < 0.45 else 4  # double-time tracking: 8 ticks per bar
    # The downbeat is the tick phase with the strongest kick drum.
    onset = librosa.onset.onset_strength(y=librosa.effects.percussive(y), sr=sr, fmax=200, n_mels=32)
    times = librosa.times_like(onset, sr=sr)
    strength = [np.mean([onset[np.argmin(abs(times - b))] for b in beats[k::per_bar]]) for k in range(per_bar)]
    bars = beats[int(np.argmax(strength))::per_bar]
    beat = float(np.median(np.diff(bars))) / 4
    grid = {
        "bpm": round(60 / beat, 2),
        "beat": round(beat, 5),
        "downbeat": round(float(bars[0]), 3),
        "bars": [round(float(b), 3) for b in bars],
        "duration": round(len(y) / sr, 3),
    }
    cache[key] = grid
    CACHE.write_text(json.dumps(cache) + "\n")
    return grid


def load_track(name, sr=48000):
    """Load and normalize a track, finding its first full beat-drop bar."""
    import librosa

    path = ROOT / "music" / name
    grid = beat_grid(path)
    audio, _ = librosa.load(str(path), sr=sr, mono=False)
    audio = np.atleast_2d(audio)
    if audio.shape[0] == 1:
        audio = np.vstack([audio, audio])
    groove = audio[:, int(grid["downbeat"] * sr): int(grid["bars"][-2] * sr)]
    groove_rms = max(1e-6, float(np.sqrt(np.mean(groove ** 2))))
    audio = audio * (BED_RMS / groove_rms)
    loud = [
        b for b, n in zip(grid["bars"], grid["bars"][1:])
        if float(np.sqrt(np.mean(audio[:, int(b * sr): int(n * sr)] ** 2))) >= 0.70 * BED_RMS
    ]
    drop = loud[0] if loud else grid["downbeat"]
    return {"name": name, "audio": audio, "grid": grid, "bar": 4 * grid["beat"], "drop": drop}


def build_bed(names, seconds, dest):
    """Chain the tracks into one bed at least `seconds` long, each cut on bar lines.

    Every change of track is a one-bar equal-power crossfade that starts on a bar of the
    outgoing track, with the incoming track entering on a downbeat of its own.
    """
    import soundfile as sf

    sr = 48000
    tracks = []
    for name in names:
        t = load_track(name, sr=sr)
        t["entry"] = t["drop"]
        tracks.append(t)

    total = int(seconds * sr) + sr
    out = np.zeros((2, total + 10 * sr), dtype=np.float32)
    pos, prev_bar, i = 0, 0.0, 0
    while pos < total:
        track = tracks[i % len(tracks)]
        start = track["entry"]
        piece = track["audio"][:, int(start * sr): int(track["grid"]["bars"][-2] * sr)].copy()
        if i == 0:
            at = 0
        else:
            xf = int(prev_bar * sr)
            at = pos - xf
            ramp = np.linspace(0, np.pi / 2, xf)
            out[:, at:pos] *= np.cos(ramp)
            piece[:, :xf] *= np.sin(ramp)
        end = min(out.shape[1], at + piece.shape[1])
        out[:, at:end] += piece[:, : end - at]
        pos, prev_bar, i = end, track["bar"], i + 1
    sf.write(str(dest), out[:, :total].T, sr, subtype="PCM_16")
    return dest


def build_scored_bed(segments, default_tracks, seconds, dest):
    """Build a story-synced stereo music bed where each segment's beat drop lands on `drop_at`."""
    import soundfile as sf

    sr = 48000
    total = int(seconds * sr) + sr
    out = np.zeros((2, total), dtype=np.float32)
    cache = {}

    def _get(name):
        if name not in cache:
            cache[name] = load_track(name, sr=sr)
        return cache[name]

    fallback_list = list(default_tracks or [])
    for seg in segments:
        s0 = max(0.0, float(seg["start"]))
        s1 = min(seconds, float(seg["end"]))
        seg_len = s1 - s0
        if seg_len <= 0.05:
            continue
        seg_n = int(round(seg_len * sr))
        track = _get(seg["track"])
        mode = seg.get("mode", "normal")
        buf = np.zeros((2, seg_n), dtype=np.float32)

        if mode == "intro_loop":
            # Quiet atmospheric loop from the track's pre-drop intro (no drums).
            drop_t = track["drop"]
            loop_end = drop_t if drop_t >= 4.0 else min(track["grid"]["bars"][4], track["audio"].shape[1] / sr)
            src = track["audio"][:, : int(loop_end * sr)].copy()
            if src.shape[1] < int(1.0 * sr):
                src = track["audio"][:, : int(min(12.0, track["audio"].shape[1] / sr) * sr)].copy()
            xf = min(int(1.2 * sr), src.shape[1] // 4)
            pos = 0
            while pos < seg_n:
                piece = src.copy()
                if pos == 0:
                    at = 0
                else:
                    at = max(0, pos - xf)
                    ov = pos - at
                    if ov > 0:
                        ramp = np.linspace(0, np.pi / 2, ov)
                        buf[:, at:pos] *= np.cos(ramp)
                        piece[:, :ov] *= np.sin(ramp)
                take = min(seg_n - at, piece.shape[1])
                buf[:, at: at + take] += piece[:, :take]
                pos = at + take
                if pos <= at:
                    break
        else:
            drop_at = seg.get("drop_at")
            if drop_at is not None:
                pre_roll = max(0.0, float(drop_at) - s0)
                t_src = max(0.0, track["drop"] - pre_roll)
                pad_s = max(0.0, pre_roll - track["drop"])
            else:
                t_src = 0.0
                pad_s = 0.0
            pad_n = int(round(pad_s * sr))
            end_src = track["grid"]["bars"][-2]
            first_piece = track["audio"][:, int(round(t_src * sr)): int(round(end_src * sr))].copy()
            pos = min(seg_n, pad_n)
            take = min(seg_n - pos, first_piece.shape[1])
            if take > 0:
                buf[:, pos: pos + take] += first_piece[:, :take]
            pos += take
            prev_bar = track["bar"]
            chain = [n for n in fallback_list if n != seg["track"]] + [seg["track"]]
            ci = 0
            while pos < seg_n:
                nxt = _get(chain[ci % len(chain)])
                ci += 1
                piece = nxt["audio"][:, int(round(nxt["drop"] * sr)): int(round(nxt["grid"]["bars"][-2] * sr))].copy()
                xf = min(int(round(prev_bar * sr)), pos, piece.shape[1] // 2)
                at = pos - xf
                if xf > 0:
                    ramp = np.linspace(0, np.pi / 2, xf)
                    buf[:, at:pos] *= np.cos(ramp)
                    piece[:, :xf] *= np.sin(ramp)
                take = min(seg_n - at, piece.shape[1])
                buf[:, at: at + take] += piece[:, :take]
                pos = at + take
                prev_bar = nxt["bar"]

        fade_in_n = min(seg_n // 2, int(round(float(seg.get("fade_in", 1.5)) * sr)))
        fade_out_n = min(seg_n // 2, int(round(float(seg.get("fade_out", 1.2)) * sr)))
        if fade_in_n > 0:
            buf[:, :fade_in_n] *= np.linspace(0.0, 1.0, fade_in_n)
        if fade_out_n > 0:
            buf[:, seg_n - fade_out_n:] *= np.linspace(1.0, 0.0, fade_out_n)
        gain = float(seg.get("gain", 1.0))
        i0 = int(round(s0 * sr))
        i1 = min(total, i0 + seg_n)
        out[:, i0:i1] += buf[:, : i1 - i0] * gain

    sf.write(str(dest), out[:, :total].T, sr, subtype="PCM_16")
    return dest
