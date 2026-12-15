"""Shared Black Lab Manim kit for The Biomedical AI Paper Club.

CHANNEL.md design tokens:
  - Pure #000000 black background, zero grid, zero corner glows.
  - Monochrome white/slate typography + semantic accents:
      * EMERALD #34D399 -> verified wins, real biology, positive signals
      * AMBER   #FBBF24 -> key insights, highlights, test-time scaling
      * ROSE    #FB7185 -> caveats, failures, "the catch"
      * CYAN    #38BDF8 -> secondary systems, tools, immune/molecular context
  - AST safety rule: helpers in this module ONLY build and return Mobjects.
    Never call scene.play() or scene.wait() inside helpers; keep every
    self.play() a top-level statement in each PaperClub beat method so
    booth.py AST timing stays exact.
"""

from pathlib import Path

from manim import (
    BOLD,
    DL,
    DOWN,
    LEFT,
    RIGHT,
    UP,
    Circle,
    Group,
    ImageMobject,
    RoundedRectangle,
    Text,
    VGroup,
    config,
)

BG = "#000000"
PANEL = "#0F1115"
BORDER = "#262A34"
TEXT = "#F8FAFC"
MUTED = "#94A3B8"
TAG = "#475569"
EMERALD = "#34D399"
AMBER = "#FBBF24"
ROSE = "#FB7185"
CYAN = "#38BDF8"

# Safe center X for `face` PiP beats (leaves left x < -1.8 open for camera overlay)
PIP_X = 2.15


def configure_black_lab(width=1920, height=1080, fps=30):
    """Apply standardized 1080p30 pure-black Manim render settings."""
    config.background_color = BG
    config.pixel_width = width
    config.pixel_height = height
    config.frame_rate = fps
    config.max_files_cached = -1


def backdrop(tag_text="Paper Club"):
    """Subtle bottom-left episode watermark on pure #000000."""
    lbl = mono(tag_text, 16, TAG).to_corner(DL, buff=0.28)
    lbl.set_z_index(-2)
    return lbl


def headline(text, size=42, color=TEXT):
    """Bold Avenir Next display headline."""
    return Text(text, font="Avenir Next", font_size=size, color=color, weight=BOLD)


def sans(text, size=24, color=TEXT, bold=False):
    """Clean Avenir Next body or label text."""
    return Text(text, font="Avenir Next", font_size=size, color=color, weight=BOLD if bold else "NORMAL")


def mono(text, size=18, color=TEXT):
    """Crisp Menlo monospace text for tags, numbers, and code."""
    return Text(text, font="Menlo", font_size=size, color=color)


def pill(text, color=EMERALD, size=18):
    """Compact bordered monospace pill badge."""
    t = mono(text, size, color)
    box = RoundedRectangle(
        width=t.width + 0.42,
        height=t.height + 0.24,
        corner_radius=0.12,
        fill_color=PANEL,
        fill_opacity=1.0,
        stroke_color=color,
        stroke_width=1.6,
    )
    return VGroup(box, t)


def card(width, height, border_color=BORDER, fill=PANEL, radius=0.14):
    """Standardized dark-lab surface card."""
    return RoundedRectangle(
        width=width,
        height=height,
        corner_radius=radius,
        fill_color=fill,
        fill_opacity=1.0,
        stroke_color=border_color,
        stroke_width=1.8,
    )


def stat_badge(value, label, color=EMERALD, width=3.2, height=1.55, value_size=40, label_size=15):
    """High-contrast metric card (big number + monospace caption)."""
    box = card(width, height, border_color=color)
    val_t = headline(value, value_size, color).move_to(box.get_top() + DOWN * 0.54)
    lbl_t = mono(label, label_size, MUTED).move_to(box.get_bottom() + UP * 0.38)
    return VGroup(box, val_t, lbl_t)


def agent_node(title, subtitle, color=EMERALD, width=3.2, height=1.05):
    """Compact agent/module node for multi-agent architecture diagrams."""
    box = card(width, height, border_color=color, radius=0.12)
    t = sans(title, 21, TEXT, bold=True).move_to(box.get_top() + DOWN * 0.34)
    sub = mono(subtitle, 14, color).move_to(box.get_bottom() + UP * 0.30)
    return VGroup(box, t, sub)


def verdict_stamp(text="WATCH IT", subtext="HYPOTHESIS ENGINE", color=AMBER):
    """Bold episode verdict header + scope pill."""
    stamp = headline(f"VERDICT: {text}", 48, color)
    scope = pill(subtext, color, 17).next_to(stamp, DOWN, buff=0.20)
    return VGroup(stamp, scope)


def figure_card(path, max_w=10.8, max_h=5.2, border_color=BORDER, label=None, dark_bg=False):
    """Frame a real paper figure (white specimen plate) or pure-black NanoBanana diagram.

    Returns (group, img). Always position `group` BEFORE calling `figure_callout(img, ...)`.
    """
    img = ImageMobject(str(Path(path)))
    scale = min(max_w / img.width, max_h / img.height)
    img.scale(scale)
    pad = 0.14
    frame = RoundedRectangle(
        width=img.width + 2 * pad,
        height=img.height + 2 * pad,
        corner_radius=0.12,
        fill_opacity=0,
        stroke_color=border_color,
        stroke_width=2.2,
    ).move_to(img)
    if dark_bg:
        img.set_z_index(1)
        frame.set_z_index(2)
        grp = Group(img, frame)
    else:
        white_bg = RoundedRectangle(
            width=img.width + 0.12,
            height=img.height + 0.12,
            corner_radius=0.08,
            fill_color="#FFFFFF",
            fill_opacity=1.0,
            stroke_width=0,
        ).move_to(img)
        white_bg.set_z_index(0)
        img.set_z_index(1)
        frame.set_z_index(2)
        grp = Group(white_bg, img, frame)
    if label:
        lbl = mono(label, 15, MUTED).next_to(frame, DOWN, buff=0.14)
        grp.add(lbl)
    return grp, img


def figure_callout(img, box, color=EMERALD, label=None, label_dir=UP):
    """Create a coordinate-verified highlight rectangle over a positioned `img`.

    `box` is normalized `(x0, y0, x1, y1)` in `[0.0, 1.0]` relative to `img`'s
    top-left corner. Must be called AFTER `figure_card`'s group is positioned.
    """
    x0, y0, x1, y1 = box
    assert 0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0, f"Invalid box: {box}"
    left = img.get_left()[0] + x0 * img.width
    right = img.get_left()[0] + x1 * img.width
    top = img.get_top()[1] - y0 * img.height
    bottom = img.get_top()[1] - y1 * img.height
    rect = RoundedRectangle(
        width=max(0.12, right - left),
        height=max(0.12, top - bottom),
        corner_radius=0.06,
        stroke_color=color,
        stroke_width=3.5,
        fill_opacity=0,
    ).move_to([(left + right) / 2, (top + bottom) / 2, 0])
    rect.set_z_index(5)
    if not label:
        return rect
    tag = pill(label, color, 14).next_to(rect, label_dir, buff=0.10)
    tag.set_z_index(6)
    return VGroup(rect, tag)


def dot_row(n_total, n_active, active_color=EMERALD, idle_color=ROSE, radius=0.28, buff=0.22):
    """Visual ratio row (e.g. 2 of 3 hits, or 9 of 10 fails)."""
    items = []
    for i in range(n_total):
        is_hit = i < n_active
        c = active_color if is_hit else idle_color
        circ = Circle(
            radius=radius,
            stroke_color=c,
            stroke_width=2.4,
            fill_color=c if is_hit else PANEL,
            fill_opacity=0.22 if is_hit else 1.0,
        )
        sym = sans("✓" if is_hit else "×", int(radius * 72), c, bold=True)
        items.append(VGroup(circ, sym))
    return VGroup(*items).arrange(RIGHT, buff=buff)
