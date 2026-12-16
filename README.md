# Paper Booth

**A local-first Antigravity MCP App studio for Manim science videos.**  
Write a script, record one slide at a time in your browser or Antigravity side pane, and let local Whisper + FFmpeg auto-sync every animation and assemble the final 16:9 or 9:16 video—with zero manual timeline editing.

![Paper Booth Studio UI](docs/paper-booth-ui.png)

Built to power **[The Biomedical AI Paper Club](https://www.youtube.com/@biomedical_ai_pc)** ([companion episode repo](https://github.com/Prgrmmrjns/paper_club) · [jonaswolber.dev](https://jonaswolber.dev)).

## Features

- **Slide-by-Slide Teleprompter & Recorder (`booth.py` + `booth.html`):** Record mic-only or camera+mic takes per slide with live level metering, multi-take selection, and soft-delete protection (`.trash/`).
- **Antigravity Side-Pane MCP App (`paper_booth_mcp.py`):** Embeds Paper Booth directly inside Antigravity (`open_paper_booth`) with SSE live sync and tools to jump slides, update scripts, inspect take telemetry, and hot-reload clips.
- **AST-Exact Manim Step Slicing:** Parses top-level `self.play(...)` calls in `episode.py` and slices Manim partial movie files 1:1 to your spoken `anchors` in `booth.json`.
- **Single-Slide Draft Hot-Rendering:** Re-render just one edited slide in seconds (`480p15` draft or `1080p30` HD) and push it live to the open UI via SSE.
- **Local Transcription & Beat-Drop Music Scoring (`music_beats.py`):** Uses local `mlx-whisper` / `openai-whisper` for anchor cue alignment, trims dead air, normalizes speech loudness (`-18 LUFS`), and supports declarative `music_score` cues in `booth.json` that align each track's real pre-drop intro and percussion drop onto exact spoken words (plus drumless `intro_loop` beds and sidechain ducking).
- **Continuous Ken Burns Motion:** Set `"ken_burns": true` in `booth.json` to keep image/meme slides alive with smooth zoom/drift across multi-second narration holds.
- **16:9 & 9:16 Assembly:** Supports default-ON PiP camera overlays (`face`), full-camera skits (`fullcam`), channel intro/outro stings, and YouTube Shorts.

## Quickstart (60 Seconds)

### Prerequisites
- **Python 3.11+**
- **`ffmpeg` & `ffprobe`** (`brew install ffmpeg` on macOS)

### 1. Install dependencies
```bash
git clone https://github.com/Prgrmmrjns/paper-booth.git
cd paper-booth
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Render the 3-slide demo episode
```bash
cd examples/demo-episode
../../.venv/bin/manim -r 1920,1080 --fps 30 episode.py PaperClub
```

### 3. Launch Paper Booth
```bash
cd ../..
.venv/bin/python booth.py examples/demo-episode
```
Open `http://127.0.0.1:8765`, record the 3 slides, and click **Assemble** to build your final MP4.

## Using as an Antigravity MCP Plugin

The `plugin/` folder contains the Antigravity plugin manifest (`plugin.json`), icon (`assets/logo.svg`), and an example MCP config (`plugin/mcp_config.example.json`):

```json
{
  "mcpServers": {
    "paper-booth": {
      "command": "python3",
      "args": ["/path/to/paper-booth/paper_booth_mcp.py"],
      "env": {
        "PAPER_BOOTH_EPISODES_DIR": "/path/to/your/episodes"
      }
    }
  }
}
```

Set `PAPER_BOOTH_EPISODES_DIR` to wherever your episode folders live (defaults to `./episodes` if present, otherwise `./examples`).

## Repository Layout

| File / Folder | Purpose |
|---|---|
| `booth.py` | Local studio server, AST step slicer, Whisper alignment, Ken Burns & FFmpeg assembly |
| `booth.html` | Dark-lab teleprompter, audio/video take recorder, live waveform & SSE sync UI |
| `paper_booth_mcp.py` | Zero-dependency stdio MCP App server for Antigravity |
| `paper_club_kit.py` | Reusable pure-black (`#000000`) Manim components (cards, pills, badges, callouts) |
| `sync_narration.py` | Local Whisper word-timestamp alignment & duration helpers |
| `music_beats.py` | Beat-aligned background music helpers |
| `mcp_app/` | TypeScript MCP App bridge (`shell.ts`, `build_mcp_app.mjs` -> `mcp_app_shell.html`) |
| `examples/demo-episode/` | Minimal 3-beat `RECORD.md` + `booth.json` + `episode.py` starter |
| `plugin/` | Antigravity plugin manifest, icon & example `mcp_config.json` |

## License

MIT — see [LICENSE](./LICENSE).
