"""Editing styles. Each one is a set of real decisions an editor would make:
how long to hold a shot, how to cut into it, how far to push the lens, how to grade.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Style:
    name: str
    description: str
    beats_per_cut: list[int]        # cycles; 2 = cut every two beats
    transition: str                  # cut | flash | dip | mixed
    zoom_range: tuple[float, float]  # punch-in start/end scale per shot
    zoom_mode: str                   # in | out | alternate | none
    slowmo_count: int                # how many shots get a slow-motion beat
    slowmo_rate: float
    speedup_rate: float              # for low-interest filler shots
    saturation: float
    contrast: float
    warmth: float                    # >0 warms highlights, <0 cools
    vignette: float                  # 0..1
    sharpen: float
    shake: float                     # handheld energy added on impact beats, px
    caption_style: str
    hold_first: float                # extra seconds on the hook shot
    default_duration: float
    whip_pan: bool = False
    freeze_hook: bool = False
    # blended transitions: a pool to draw from, how long, and how often
    xfade_pool: list[str] = field(default_factory=list)
    xfade_dur: float = 0.3
    xfade_every: int = 0          # 0 = never; N = roughly every Nth cut
    # film look
    halation: float = 0.0
    bloom: float = 0.0
    grain: float = 0.0
    fringe: float = 0.0
    # motion: automatic speed ramps per reel, and beat punch-ins (off|light|on|heavy)
    ramps: int = 0
    punch: str = "off"
    extras: dict = field(default_factory=dict)


STYLES: dict[str, Style] = {
    "punchy": Style(
        name="punchy",
        description="Fast beat-matched cuts, aggressive punch-ins, flash transitions. The default reel grammar.",
        beats_per_cut=[2, 2, 2, 4, 2, 2, 1, 1],
        transition="flash",
        zoom_range=(1.0, 1.10),
        zoom_mode="alternate",
        slowmo_count=1, slowmo_rate=0.5, speedup_rate=1.35,
        saturation=1.18, contrast=1.10, warmth=0.03, vignette=0.22, sharpen=0.6,
        shake=2.0,
        xfade_pool=["zoomin", "pixelize", "hblur"], xfade_dur=0.18, xfade_every=4,
        halation=0.28, grain=0.12, fringe=0.10,
        caption_style="pop", hold_first=0.35, default_duration=22.0,
        ramps=1, punch="on",
    ),
    "hype": Style(
        name="hype",
        description="Maximum energy: cuts on every beat, hard zooms, speed ramps, heavy grade.",
        beats_per_cut=[1, 1, 2, 1, 1, 1, 2, 4],
        transition="mixed",
        zoom_range=(1.0, 1.16),
        zoom_mode="alternate",
        slowmo_count=2, slowmo_rate=0.45, speedup_rate=1.6,
        saturation=1.3, contrast=1.18, warmth=0.05, vignette=0.3, sharpen=0.85,
        shake=3.5,
        xfade_pool=["pixelize", "hlslice", "zoomin", "squeezev", "distance"],
        xfade_dur=0.12, xfade_every=3,
        halation=0.38, grain=0.26, fringe=0.26,
        caption_style="pop", hold_first=0.2, default_duration=18.0,
        ramps=3, punch="heavy",
        whip_pan=True,
    ),
    "cinematic": Style(
        name="cinematic",
        description="Long holds, slow lens pushes, dip transitions, cool filmic grade.",
        beats_per_cut=[8, 8, 4, 8, 4, 4],
        transition="dip",
        zoom_range=(1.0, 1.05),
        zoom_mode="in",
        slowmo_count=2, slowmo_rate=0.6, speedup_rate=1.0,
        saturation=0.94, contrast=1.12, warmth=-0.05, vignette=0.34, sharpen=0.25,
        shake=0.0,
        xfade_pool=["fade", "fadeblack", "smoothleft", "smoothright", "radial"],
        xfade_dur=0.55, xfade_every=2,
        halation=0.45, bloom=0.20, grain=0.18, fringe=0.05,
        caption_style="lower-third", hold_first=0.8, default_duration=28.0,
    ),
    "vlog": Style(
        name="vlog",
        description="Natural pacing, hard cuts, light grade, keeps your clip audio under the music.",
        beats_per_cut=[4, 4, 2, 4, 2, 4],
        transition="cut",
        zoom_range=(1.0, 1.04),
        zoom_mode="alternate",
        slowmo_count=0, slowmo_rate=0.5, speedup_rate=1.25,
        saturation=1.08, contrast=1.04, warmth=0.02, vignette=0.12, sharpen=0.35,
        shake=0.0,
        xfade_pool=["fade"], xfade_dur=0.30, xfade_every=5,
        halation=0.15, grain=0.08,
        caption_style="subtitle", hold_first=0.5, default_duration=30.0,
        extras={"keep_audio": True},
    ),
    "story": Style(
        name="story",
        description="Caption-led. Calm visuals, steady holds, text carries the narrative.",
        beats_per_cut=[8, 4, 8, 8, 4],
        transition="cut",
        zoom_range=(1.0, 1.06),
        zoom_mode="in",
        slowmo_count=1, slowmo_rate=0.7, speedup_rate=1.0,
        saturation=1.0, contrast=1.06, warmth=0.0, vignette=0.2, sharpen=0.3,
        shake=0.0,
        xfade_pool=["fade"], xfade_dur=0.60, xfade_every=2,
        halation=0.30, grain=0.12,
        caption_style="subtitle", hold_first=1.0, default_duration=35.0,
        extras={"keep_audio": True},
    ),
}


def get(name: str) -> Style:
    try:
        return STYLES[name]
    except KeyError:
        raise SystemExit(
            f"Unknown style {name!r}. Available: {', '.join(sorted(STYLES))}"
        ) from None
