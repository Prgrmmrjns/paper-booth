#!/usr/bin/env python3
"""Zero-dependency stdio MCP server exposing Paper Booth as a native Antigravity MCP App."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent
EPISODES_DIR = Path(
    os.environ.get("PAPER_BOOTH_EPISODES_DIR")
    or (REPO_ROOT / "episodes" if (REPO_ROOT / "episodes").exists() else REPO_ROOT / "examples")
)
SHELL_HTML_PATH = REPO_ROOT / "mcp_app_shell.html"
BOOTH_SCRIPT = REPO_ROOT / "booth.py"
BOOTH_PORT = int(os.environ.get("BOOTH_PORT", "8765"))
BOOTH_URL = f"http://127.0.0.1:{BOOTH_PORT}"

APP_URI = "ui://paper-booth/app.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"

APP_UI_META: dict[str, Any] = {
    "ui": {
        "prefersBorder": False,
        "permissions": {
            "camera": {},
            "microphone": {},
        },
        "csp": {
            "frameDomains": [
                f"http://127.0.0.1:{BOOTH_PORT}",
                f"http://localhost:{BOOTH_PORT}",
            ],
            "connectDomains": [
                f"http://127.0.0.1:{BOOTH_PORT}",
                f"http://localhost:{BOOTH_PORT}",
            ],
        },
    }
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "open_paper_booth",
        "title": "Paper Booth",
        "description": (
            "Open Paper Booth natively inside Antigravity's side pane or sidebar, "
            "auto-starting the local Paper Booth server for the requested episode "
            "(defaults to the most recently edited episode, e.g. 'cellgemma'). "
            "Optionally jump straight to a specific slide id (e.g. 'hook', 'tricks-1')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "episode": {
                    "type": "string",
                    "description": "Episode folder name under paper_club/episodes/ (e.g. 'cellgemma').",
                },
                "slide": {
                    "type": "string",
                    "description": "Optional slide/view id to jump directly to (e.g. 'hook', 'tricks-1').",
                },
            },
        },
        "_meta": {
            "ui": {"resourceUri": APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Paper Booth"},
                    {"type": "global", "title": "Paper Booth"},
                ]
            },
        },
    },
    {
        "name": "paper_booth_list_episodes",
        "description": "List all Paper Club episodes, their recorded slide counts, and thumbnail/video status.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "paper_booth_get_status",
        "description": "Get detailed status of an episode: slides, script text, recorded takes, durations, and take file paths.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "episode": {
                    "type": "string",
                    "description": "Episode folder name (defaults to most recently modified episode).",
                },
            },
        },
    },
    {
        "name": "paper_booth_update_script",
        "description": "Update the teleprompter script text for a specific slide in an episode's RECORD.md and live-push it to Paper Booth.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "episode": {"type": "string", "description": "Episode folder name (e.g. 'cellgemma')."},
                "slide": {"type": "string", "description": "Slide id (e.g. 'hook', 'tricks-1')."},
                "text": {"type": "string", "description": "New script text for that slide."},
            },
            "required": ["episode", "slide", "text"],
        },
    },
    {
        "name": "paper_booth_reload_clips",
        "description": (
            "Re-cut and hot-reload Manim animation clips into the live Paper Booth after editing episode.py. "
            "When rerender=true and slide is given, renders ONLY that single slide (fast ~2-4s draft 480p15 by default, "
            "or draft=false for 1080p30 HD) and hot-pushes it to Paper Booth. Omit slide for a full 1080p30 episode render."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "episode": {"type": "string", "description": "Episode folder name (defaults to most recently modified)."},
                "rerender": {"type": "boolean", "description": "If true, run Manim on episode.py before reloading clips."},
                "draft": {"type": "boolean", "description": "When rerender=true and slide is set, render fast 480p15 draft (default: true). Set false for 1080p30."},
                "quality": {
                    "type": "string",
                    "enum": ["ql", "qm", "qh"],
                    "description": "Legacy Manim quality flag (ignored for single-slide renders; full renders always target exact 30fps).",
                },
                "slide": {"type": "string", "description": "Optional slide/beat id to hot-render & jump to (e.g. 'hook')."},
            },
        },
    },
]

_BOOTH_PROC: subprocess.Popen | None = None
_BOOTH_EPISODE: str = ""


def _default_episode() -> str:
    if not EPISODES_DIR.exists():
        return "cellgemma"
    candidates = []
    for p in EPISODES_DIR.iterdir():
        if not p.is_dir():
            continue
        if (p / "RECORD.md").exists():
            candidates.append(p)
        for sub in p.iterdir():
            if sub.is_dir() and (sub / "RECORD.md").exists():
                candidates.append(sub)
    if not candidates:
        return "cellgemma"
    candidates.sort(key=lambda p: (p / "RECORD.md").stat().st_mtime, reverse=True)
    return str(candidates[0].relative_to(EPISODES_DIR)).replace("\\", "/")


def _resolve_episode(episode: str | None) -> Path:
    name = (episode or "").strip() or _default_episode()
    path = (EPISODES_DIR / name).resolve()
    if EPISODES_DIR.resolve() not in path.parents or not path.is_dir():
        raise ValueError(f"Episode '{name}' not found under {EPISODES_DIR}")
    return path


def _fetch_running_deck() -> dict[str, Any] | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"{BOOTH_URL}/api/deck", timeout=1.2) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return None


def _post_booth(path: str, payload: dict[str, Any], timeout: float = 30.0) -> dict[str, Any] | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{BOOTH_URL}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return None


def _booth_python() -> str:
    venv_py = REPO_ROOT / ".venv" / "bin" / "python"
    return str(venv_py) if venv_py.exists() else sys.executable


def _rel_episode_id(ep_path: Path) -> str:
    return str(ep_path.resolve().relative_to(EPISODES_DIR.resolve())).replace("\\", "/")


def _ensure_booth_running(episode_path: Path) -> dict[str, Any]:
    global _BOOTH_PROC, _BOOTH_EPISODE
    ep_name = _rel_episode_id(episode_path)
    running = _fetch_running_deck()
    if running and running.get("episode") == ep_name:
        _BOOTH_EPISODE = ep_name
        return {"started": False, "episode": ep_name, "url": BOOTH_URL}

    # If a different episode is running on BOOTH_PORT, hot-switch it first; only restart if unreachable.
    if running and running.get("episode") != ep_name:
        switched = _post_booth("/api/episode", {"episode": ep_name}, timeout=15.0)
        if switched and switched.get("episode") == ep_name:
            _BOOTH_EPISODE = ep_name
            return {"started": False, "switched": True, "episode": ep_name, "url": BOOTH_URL}
        if _BOOTH_PROC and _BOOTH_PROC.poll() is None:
            _BOOTH_PROC.terminate()
            try:
                _BOOTH_PROC.wait(timeout=3)
            except subprocess.TimeoutExpired:
                _BOOTH_PROC.kill()
        else:
            subprocess.run(
                ["bash", "-c", f"lsof -ti :{BOOTH_PORT} | xargs kill 2>/dev/null || true"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        time.sleep(0.5)

    env = os.environ.copy()
    env["BOOTH_PORT"] = str(BOOTH_PORT)
    _BOOTH_PROC = subprocess.Popen(
        [_booth_python(), str(BOOTH_SCRIPT), str(episode_path)],
        cwd=str(REPO_ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    _BOOTH_EPISODE = ep_name

    deadline = time.time() + 15.0
    while time.time() < deadline:
        info = _fetch_running_deck()
        if info and info.get("episode") == ep_name:
            return {"started": True, "episode": ep_name, "url": BOOTH_URL}
        if _BOOTH_PROC.poll() is not None:
            raise RuntimeError(f"booth.py exited early with code {_BOOTH_PROC.returncode}")
        time.sleep(0.35)
    return {"started": True, "episode": ep_name, "url": BOOTH_URL, "warning": "Server still initializing clips"}


def _list_episodes() -> dict[str, Any]:
    out = []
    if EPISODES_DIR.exists():
        dirs = []
        for p in sorted(EPISODES_DIR.iterdir()):
            if not p.is_dir():
                continue
            if (p / "RECORD.md").exists():
                dirs.append(p)
            for sub in sorted(p.iterdir()):
                if sub.is_dir() and (sub / "RECORD.md").exists():
                    dirs.append(sub)
        for p in dirs:
            ep_id = str(p.relative_to(EPISODES_DIR)).replace("\\", "/")
            takes_path = p / "booth" / "takes.json"
            takes = json.loads(takes_path.read_text()) if takes_path.exists() else {}
            recorded = sum(1 for v in takes.values() if v.get("selected"))
            out.append({
                "episode": ep_id,
                "recorded_slides": recorded,
                "has_thumbnail": (p / "thumbnail.jpg").exists() or (p / "thumbnail.png").exists(),
                "has_final_mp4": (p / f"{ep_id.replace('/', '_')}.mp4").exists() or (p / f"{p.name}.mp4").exists(),
                "path": str(p),
            })
    running = _fetch_running_deck()
    return {
        "active_episode": running.get("episode") if running else None,
        "booth_url": BOOTH_URL,
        "episodes": out,
    }


def _get_status(episode: str | None) -> dict[str, Any]:
    ep_path = _resolve_episode(episode)
    sys.path.insert(0, str(REPO_ROOT))
    import booth as booth_mod

    manifest = booth_mod.load_manifest(ep_path)
    slides = []
    for v in booth_mod.views(ep_path):
        vid = v["id"]
        info = manifest.get(vid, {})
        sel = info.get("selected")
        sel_item = next((it for it in info.get("items", []) if it.get("file") == sel), None)
        slides.append({
            "id": vid,
            "title": v["title"],
            "text": v["text"],
            "recorded": bool(sel),
            "take_file": str(ep_path / "booth" / "takes" / vid / sel) if sel else None,
            "seconds": sel_item.get("seconds") if sel_item else None,
            "camera": sel_item.get("camera") if sel_item else None,
            "analysis": sel_item.get("analysis") if sel_item else None,
        })
    return {
        "episode": _rel_episode_id(ep_path),
        "recorded_count": sum(1 for s in slides if s["recorded"]),
        "total_slides": len(slides),
        "slides": slides,
    }


def _update_script(episode: str, slide: str, text: str) -> dict[str, Any]:
    ep_path = _resolve_episode(episode)
    sys.path.insert(0, str(REPO_ROOT))
    import booth as booth_mod

    res = booth_mod.save_script(ep_path, slide, text)
    if "ok" in res:
        _post_booth("/api/notify", {"event": "deck_updated", "payload": {"reason": "script", "beat": slide}}, timeout=2.0)
    return res


def _reload_clips(
    episode: str | None,
    rerender: bool = False,
    quality: str = "qh",
    slide: str = "",
    draft: bool = True,
) -> dict[str, Any]:
    ep_path = _resolve_episode(episode)
    ep_id = _rel_episode_id(ep_path)
    running = _fetch_running_deck()

    # Fast single-slide hot-render path (~2-4s) when rerender=True and slide is specified.
    if rerender and slide:
        if running and running.get("episode") == ep_id:
            reloaded = _post_booth("/api/reload", {"beat": slide, "draft": bool(draft)}, timeout=120.0) or {"ok": False}
            _post_booth("/api/notify", {"event": "goto", "payload": {"slide": slide}}, timeout=2.0)
        else:
            sys.path.insert(0, str(REPO_ROOT))
            import booth as booth_mod

            reloaded = booth_mod.render_beat_preview(ep_path, slide, draft=bool(draft))
        return {
            "episode": ep_id,
            "render": {"single_beat": True, "draft": bool(draft)},
            "reload": reloaded,
            "slide": slide,
        }

    render_info = None
    if rerender:
        venv_manim = REPO_ROOT / ".venv" / "bin" / "manim"
        manim_bin = str(venv_manim) if venv_manim.exists() else (os.environ.get("MANIM_BIN") or shutil.which("manim") or "manim")
        if not Path(manim_bin).exists():
            manim_bin = "manim"
        scene_name = "PaperClub"
        ep_py = ep_path / "episode.py"
        if ep_py.exists():
            import re as _re
            m = _re.search(r"class\s+(\w+)\s*\(\s*Scene\s*\)", ep_py.read_text(encoding="utf-8"))
            if m:
                scene_name = m.group(1)
        is_short = (
            (ep_path / "media" / "videos" / "episode" / "1920p30").exists()
            or ep_path.name == "short"
            or ep_path.name.endswith("short")
        )
        res_flag = "1080,1920" if is_short else "1920,1080"
        proc = subprocess.run(
            [manim_bin, "--fps", "30", "-r", res_flag, "episode.py", scene_name],
            cwd=str(ep_path),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-800:]
            raise RuntimeError(f"Manim render failed (exit {proc.returncode}): {tail}")
        render_info = {"rendered": True, "resolution": f"{res_flag}@30"}

    if running and running.get("episode") == ep_id:
        reloaded = _post_booth("/api/reload", {}, timeout=120.0) or {"ok": False}
        if slide:
            _post_booth("/api/notify", {"event": "goto", "payload": {"slide": slide}}, timeout=2.0)
    else:
        sys.path.insert(0, str(REPO_ROOT))
        import booth as booth_mod

        reloaded = booth_mod.reload_clips(ep_path)

    return {
        "episode": ep_id,
        "render": render_info,
        "reload": reloaded,
        "slide": slide or None,
    }


def _call_open_paper_booth(args: dict[str, Any]) -> dict[str, Any]:
    ep_path = _resolve_episode(args.get("episode"))
    ep_id = _rel_episode_id(ep_path)
    slide = str(args.get("slide") or "").strip()
    server_info = _ensure_booth_running(ep_path)
    if slide:
        _post_booth("/api/notify", {"event": "goto", "payload": {"slide": slide}}, timeout=2.0)
    payload = {
        "episode": ep_id,
        "slide": slide,
        "url": f"{BOOTH_URL}/#slide={slide}" if slide else f"{BOOTH_URL}/",
        "server": server_info,
    }
    return {
        "content": [
            {
                "type": "text",
                "text": f"Paper Booth is open for episode '{ep_id}' ({payload['url']}).",
            }
        ],
        "structuredContent": payload,
    }


def _load_shell_html() -> str:
    env_path = os.environ.get("PAPER_BOOTH_APP_HTML", "").strip()
    target = Path(env_path) if env_path else SHELL_HTML_PATH
    if not target.exists():
        raise FileNotFoundError(f"MCP App shell HTML missing at {target}")
    return target.read_text(encoding="utf-8")


def handle_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "paper-booth-mcp", "version": "1.0.0"},
            },
        }
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "resources": [
                    {
                        "uri": APP_URI,
                        "name": "Paper Booth",
                        "description": "Native Antigravity Paper Booth studio for recording slides against Manim animations.",
                        "mimeType": APP_MIME_TYPE,
                        "_meta": APP_UI_META,
                    }
                ]
            },
        }
    if method == "resources/read":
        uri = params.get("uri")
        if uri != APP_URI:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"},
            }
        try:
            html_text = _load_shell_html()
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(exc)},
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "contents": [
                    {
                        "uri": APP_URI,
                        "mimeType": APP_MIME_TYPE,
                        "text": html_text,
                        "_meta": APP_UI_META,
                    }
                ]
            },
        }
    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        try:
            if name == "open_paper_booth":
                return {"jsonrpc": "2.0", "id": req_id, "result": _call_open_paper_booth(args)}
            if name == "paper_booth_list_episodes":
                out = _list_episodes()
            elif name == "paper_booth_get_status":
                out = _get_status(args.get("episode"))
            elif name == "paper_booth_update_script":
                out = _update_script(args["episode"], args["slide"], args["text"])
            elif name == "paper_booth_reload_clips":
                out = _reload_clips(
                    args.get("episode"),
                    bool(args.get("rerender", False)),
                    str(args.get("quality") or "qh"),
                    str(args.get("slide") or "").strip(),
                    bool(args.get("draft", True)),
                )
            else:
                raise ValueError(f"Unknown tool: {name}")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(out, indent=2)}]},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                },
            }
    if req_id is not None:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return None


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle_rpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
