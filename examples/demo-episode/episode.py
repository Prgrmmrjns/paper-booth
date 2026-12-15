"""Minimal 3-beat Paper Booth demo episode."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from manim import DOWN, UP, FadeIn, Indicate, Scene, Succession

from paper_club_kit import AMBER, CYAN, EMERALD, TEXT, backdrop, configure_black_lab, headline, pill

configure_black_lab()

HOLDS = {
    "hook": 2.0,
    "how_it_works": 2.0,
    "ready_to_ship": 2.0,
}


class PaperClub(Scene):
    def construct(self):
        beats = [self.hook, self.how_it_works, self.ready_to_ship]
        for fn in beats:
            self.clear()
            fn()
            self.wait(HOLDS[fn.__name__])

    def hook(self):
        self.add(backdrop("Paper Booth · Demo"))
        t = headline("Zero-Timeline Video Studio", 44, TEXT).move_to(UP * 1.4)
        self.play(FadeIn(t, shift=DOWN * 0.08), run_time=0.7)

        p1 = pill("Script + Teleprompter", CYAN, 20).move_to(UP * 0.1)
        self.play(FadeIn(p1, shift=UP * 0.08), run_time=0.6)

        p2 = pill("Auto-Synced Manim", EMERALD, 20).move_to(DOWN * 1.1)
        self.play(Succession(FadeIn(p2, shift=UP * 0.08, run_time=0.6), Indicate(p2[1], color=EMERALD, run_time=0.5)))

    def how_it_works(self):
        self.add(backdrop("Paper Booth · Demo"))
        t = headline("Slide-by-Slide Sync", 44, TEXT).move_to(UP * 1.4)
        self.play(FadeIn(t, shift=DOWN * 0.08), run_time=0.7)

        p1 = pill("Local Whisper Cues", CYAN, 20).move_to(UP * 0.1)
        self.play(FadeIn(p1, shift=UP * 0.08), run_time=0.6)

        p2 = pill("Ken Burns Holds", AMBER, 20).move_to(DOWN * 1.1)
        self.play(FadeIn(p2, shift=UP * 0.08), run_time=0.6)

    def ready_to_ship(self):
        self.add(backdrop("Paper Booth · Demo"))
        t = headline("One-Click Assembly", 44, TEXT).move_to(UP * 1.4)
        self.play(FadeIn(t, shift=DOWN * 0.08), run_time=0.7)

        p1 = pill("16:9  &  9:16", EMERALD, 20).move_to(UP * 0.1)
        self.play(FadeIn(p1, shift=UP * 0.08), run_time=0.6)

        p2 = pill("Record -> Assemble -> Ship", CYAN, 20).move_to(DOWN * 1.1)
        self.play(Succession(FadeIn(p2, shift=UP * 0.08, run_time=0.6), Indicate(p2[1], color=CYAN, run_time=0.5)))
