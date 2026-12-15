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


def build_bed(names, seconds, dest):
    """Chain the tracks into one bed at least `seconds` long, each cut on bar lines.

    Every change of track is a one-bar equal-power crossfade that starts on a bar of the
    outgoing track, with the incoming track entering on a downbeat of its own.
    """
    import librosa
    import soundfile as sf

    sr = 48000
    tracks = []
    for name in names:
        path = ROOT / "music" / name
        grid = beat_grid(path)
        audio, _ = librosa.load(str(path), sr=sr, mono=False)
        audio = np.atleast_2d(audio)
        if audio.shape[0] == 1:
            audio = np.vstack([audio, audio])
        groove = audio[:, int(grid["downbeat"] * sr): int(grid["bars"][-2] * sr)]
        audio = audio * (BED_RMS / max(1e-6, float(np.sqrt(np.mean(groove ** 2)))))
        # a later track joins on the first bar where its groove is really playing, past any quiet opening
        loud = [b for b, n in zip(grid["bars"], grid["bars"][1:])
                if np.sqrt(np.mean(audio[:, int(b * sr): int(n * sr)] ** 2)) >= 0.6 * BED_RMS]
        entry = loud[0] if loud else grid["downbeat"]
        tracks.append({"audio": audio, "grid": grid, "bar": 4 * grid["beat"], "entry": entry})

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
