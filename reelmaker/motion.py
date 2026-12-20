"""Speed ramps and beat-reactive punch-ins.

A speed ramp changes a shot's speed *within* the shot: fast into a beat, then
slow motion from the hit. The cut points do not move. The shot still plays for
exactly its timeline duration; only how much source it consumes changes.

A punch-in is a quick zoom pulse that lands on a beat and eases out. Small ones
mark the downbeats; a drop gets a bigger one and a brief exposure flash.

Both are expressed as ffmpeg expressions, so they render in the same pass as
everything else.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

RAMP_PRESETS = ("smash", "bounce", "rush")
DEFAULT_FAST = 2.2
DEFAULT_SLOW = 0.4
EASE = 0.28            # seconds to change speed; shorter reads as a jolt

PUNCH_LEVELS = ("off", "light", "on", "heavy")
PULSE_TAU = 0.12       # decay of a punch-in, seconds
PULSE_LEN = 0.6        # a pulse is cut off after this; exp(-5) is invisible anyway
FLASH_TAU = 0.08
FLASH_LEN = 0.4


# ---- speed ramps ------------------------------------------------------------

@dataclass
class Ramp:
    preset: str
    hit: float | None = None        # seconds into the shot; None = pick a beat
    fast: float = DEFAULT_FAST
    slow: float = DEFAULT_SLOW


def parse_ramp(text: str) -> Ramp:
    """`smash`, `bounce@0.9`, `rush@1.2`."""
    name, _, at = text.partition("@")
    name = name.strip().lower()
    if name not in RAMP_PRESETS:
        raise ValueError(f"unknown ramp {name!r} (use {', '.join(RAMP_PRESETS)})")
    return Ramp(name, float(at) if at else None)


def keyframes(ramp: Ramp, duration: float) -> list[tuple[float, float]]:
    """(time into shot, speed) pairs; speed eases between them."""
    d = duration
    h = min(max(ramp.hit if ramp.hit is not None else d * 0.45, 0.0), d)
    e = min(EASE, max(0.05, h * 0.6))
    f, s = ramp.fast, ramp.slow
    if ramp.preset == "smash":           # tear in, slam into slow motion on the hit
        kf = [(0.0, f), (h - e, f), (h, s), (d, s)]
    elif ramp.preset == "bounce":        # fast, slow on the hit, fast again out of it
        hold = min(0.45, (d - h) * 0.4)
        back = min(EASE, max(0.05, (d - h - hold) * 0.8))
        kf = [(0.0, f), (h - e, f), (h, s), (h + hold, s), (h + hold + back, f), (d, f)]
    else:                                # rush: real time, then accelerate into the cut
        kf = [(0.0, 1.0), (h, 1.0), (d, f)]
    out: list[tuple[float, float]] = []
    for t, v in kf:
        t = min(max(t, 0.0), d)
        if out and t <= out[-1][0] + 1e-6:
            out[-1] = (out[-1][0], v)
        else:
            out.append((t, v))
    return out


def speed_at(kf: list[tuple[float, float]], t: np.ndarray) -> np.ndarray:
    """Speed at time t, smoothstep-eased between keyframes."""
    t = np.asarray(t, dtype=float)
    out = np.full(t.shape, kf[-1][1])
    out[t <= kf[0][0]] = kf[0][1]
    for (t0, v0), (t1, v1) in zip(kf, kf[1:]):
        m = (t >= t0) & (t <= t1)
        u = (t[m] - t0) / max(t1 - t0, 1e-9)
        out[m] = v0 + (v1 - v0) * (u * u * (3 - 2 * u))
    return out


def source_curve(kf: list[tuple[float, float]], duration: float,
                 step: float = 1 / 1200) -> tuple[np.ndarray, np.ndarray]:
    """Output time -> source seconds consumed, integrated finely."""
    n = max(2, int(np.ceil(duration / step)) + 1)
    t = np.linspace(0.0, duration, n)
    v = speed_at(kf, t)
    x = np.concatenate([[0.0], np.cumsum((v[1:] + v[:-1]) / 2 * np.diff(t))])
    return t, x


def source_span(kf: list[tuple[float, float]], duration: float) -> float:
    return float(source_curve(kf, duration)[1][-1])


FIT_TOL = 1e-3         # a ramp may ask this much more source than there is (float noise)


def ramp_fit(seg, ramp: Ramp) -> tuple[float, float]:
    """(source seconds the ramp plays, source seconds there are for it) on a segment.

    There is room up to the end of the detected shot, not just the file: a ramp
    that ran on past a camera cut played the next scene at the fast speed. (A shot
    list's segments end at the file's end: edit.build_shot_plan.) An outgoing blend
    (seg.tail_out, timeline seconds) plays on past the ramp at its last speed, so
    that much source is taken off the room. The ramp fits when span <= room + FIT_TOL.
    The Studio pages mirror this (studio.js STUDIO.srcSpan, STUDIO.rampTail).
    """
    kf = keyframes(ramp, seg.duration)
    span = source_span(kf, seg.duration)
    end = min(seg.src_duration or 1e9, seg.shot_end or 1e9)
    if seg.is_still:
        end = seg.src_duration or 1e9
    return span, end - seg.src_in - seg.tail_out * kf[-1][1]


def setpts_expr(kf: list[tuple[float, float]], duration: float, *, fps: int,
                lead_in: float = 0.0, tail_out: float = 0.0) -> str:
    """setpts expression mapping source time to output time.

    The inverse of the speed curve, as a sum of clipped linear pieces with a knot
    on every output frame, so the frames the encoder keeps are placed exactly.
    Lead-in and tail-out (overlap lent to a blended transition) run at the speed
    at that edge of the ramp.
    """
    t, x = source_curve(kf, duration)
    knots_t = np.linspace(0.0, duration, max(2, int(round(duration * fps)) + 1))
    knots_x = np.interp(knots_t, t, x)
    s0, s1 = kf[0][1], kf[-1][1]
    # T: source seconds relative to src_in (negative inside the lead-in).
    T = f"((PTS-STARTPTS)*TB-{lead_in * s0:.6f})"
    terms = [f"min({T},0)/{s0:.6f}"]
    for k in range(len(knots_t) - 1):
        w = knots_x[k + 1] - knots_x[k]
        if w <= 1e-9:
            continue
        m = (knots_t[k + 1] - knots_t[k]) / w
        terms.append(f"{m:.6f}*clip({T}-{knots_x[k]:.6f},0,{w:.6f})")
    terms.append(f"max({T}-{knots_x[-1]:.6f},0)/{s1:.6f}")
    return f"({_balanced_sum(terms)}+{lead_in:.6f})/TB"


def _balanced_sum(terms: list[str]) -> str:
    """a+b+c+... nested as a balanced tree. ffmpeg's expression parser fails ("Cannot
    allocate memory") on a flat sum of about 100 terms - one knot per frame meant any
    ramp longer than ~1.5 s at 60 fps; nested, 600 terms parse (measured)."""
    if len(terms) == 1:
        return f"({terms[0]})"
    mid = len(terms) // 2
    return f"({_balanced_sum(terms[:mid])}+{_balanced_sum(terms[mid:])})"


# ---- choosing hits and applying ramps ---------------------------------------

def _beats_in(grid, music_start: float, a: float, b: float) -> np.ndarray:
    if grid is None or grid.beats.size == 0:
        return np.zeros(0)
    tl = grid.beats - music_start
    return tl[(tl >= a) & (tl <= b)]


def drops(grid, *, rise_db: float = 4.0, rise_wide_db: float = 3.0,
          attack: float = 1.8, lift_db: float = 4.5, lift_attack: float = 1.2) -> np.ndarray:
    """Downbeats where the track comes in hard after something quieter.

    Three tests, all needed. The bar after must be louder than the bar before
    (`rise_db`) and than the four bars before (`rise_wide_db`): a breakdown
    breathes with one-bar gaps, and the bar after a gap passes the first test
    alone. And it must hit harder, not just swell (`attack`, onset strength
    against the four bars before).

    Checked on two tracks with known structure: 'I Remember' (drop at 1:29.79
    found; breakdown gaps and the gradual bass return at 3:59 not), and the
    portrait-folder nature track (the +6 dB lift at 32.0 s found; onset blips at
    16 s and 24 s, where it actually gets quieter, not).

    A drop after a build that is already busy passes neither the one-bar rise
    nor `attack`: the reel song's drops at 104.5 s and 184.6 s rise +6.6 and
    +5.0 dB over the four bars before, but only 1.3x and 1.6x in onset strength.
    So a sustained lift also counts - `lift_db` over the four bars before, held
    for two bars, hitting at least `lift_attack` harder. One drop per build: of
    candidates within three bars, the strongest is kept.
    """
    if grid is None or grid.downbeats.size == 0 or getattr(grid, "power", None) is None:
        return np.zeros(0)
    bar = grid.beat_period * 4
    env, et = grid.onset_env, grid.env_times

    def onset(a: float, b: float) -> float | None:
        m = (et >= a) & (et < b)
        return float(env[m].mean()) if m.any() else None

    found = []
    for d in grid.downbeats:
        if d < bar * 4:
            continue
        after, b1, b4 = grid.level_db(d, d + bar), grid.level_db(d - bar, d), \
            grid.level_db(d - 4 * bar, d)
        oa, o4 = onset(d, d + bar), onset(d - 4 * bar, d)
        if None in (after, b1, b4, oa, o4):
            continue
        hit = oa / max(o4, 1e-6)
        sharp = after - b1 >= rise_db and after - b4 >= rise_wide_db and hit >= attack
        held = grid.level_db(d, d + 2 * bar)
        lift = (after - b4 >= lift_db and held is not None and held - b4 >= lift_db
                and hit >= lift_attack)
        if sharp or lift:
            found.append((float(d), (after - b4) * hit))
    out: list[float] = []
    for d, _ in sorted(found, key=lambda f: -f[1]):
        if all(abs(d - o) > 3 * bar - 1e-6 for o in out):
            out.append(d)
    return np.array(sorted(out))


MIN_AUTO_SHOT = 1.4    # a ramp needs room: fast, ease, then slow long enough to see


def resolve_ramps(plan, grid, music_start: float, *, auto: int = 0,
                  analyses=None) -> list[str]:
    """Fix every ramp's hit and source span, and pick automatic ones.

    Returns warnings. A ramp asked for by hand that does not fit its clip is an
    error; an automatic one that does not fit is quietly skipped.

    Automatic ramps go where they read: shots long enough to show both speeds,
    with something moving in them (a ramp on a still lake changes nothing you
    can see), hit on a strong beat - a drop first.
    """
    by_path = {a.path.resolve(): a for a in (analyses or [])}

    def movement(seg) -> float:
        clip = by_path.get(seg.src.resolve())
        if clip is None or clip.times.size == 0:
            return 0.0
        m = (clip.times >= seg.src_in) & (clip.times < seg.src_in + seg.duration * 1.5)
        return float(clip.motion[m].mean()) if m.any() else 0.0

    warnings: list[str] = []
    segs = plan.segments
    drop_t = set(np.round(drops(grid) - music_start, 3).tolist()) if grid is not None else set()

    def fit(seg, ramp: Ramp) -> float | None:
        span, avail = ramp_fit(seg, ramp)
        return span if span <= avail + FIT_TOL else None

    def pick_hit(seg) -> float:
        a, b = seg.timeline_start + seg.duration * 0.25, seg.timeline_start + seg.duration * 0.75
        beats = _beats_in(grid, music_start, a, b)
        if beats.size == 0:
            return seg.duration * 0.45
        mid = seg.timeline_start + seg.duration * 0.45
        if grid is not None and grid.env_times.size:
            strength = np.array([grid.strength_at(b_ + music_start) for b_ in beats])
            best = beats[int(np.argmax(strength - 0.2 * np.abs(beats - mid) / seg.duration))]
        else:
            best = beats[int(np.argmin(np.abs(beats - mid)))]
        return float(best - seg.timeline_start)

    def apply(seg, ramp: Ramp, *, strict: bool, where: str) -> bool:
        if ramp.hit is None:
            ramp.hit = pick_hit(seg)
        span = fit(seg, ramp)
        while span is None and not strict and ramp.fast > 1.3:
            ramp.fast = round(ramp.fast - 0.2, 2)       # ask for less source
            span = fit(seg, ramp)
        if span is None:
            need, avail = ramp_fit(seg, ramp)
            blend = seg.tail_out * keyframes(ramp, seg.duration)[-1][1]
            msg = (f"{where}: {seg.src.name} needs {need:.2f}s of source from "
                   f"{seg.src_in:.2f}s for a {ramp.preset} ramp"
                   + (f" plus {blend:.2f}s for the blend out of it" if blend > 0.005 else "")
                   + f"; the clip is {seg.src_duration:.2f}s long, so {need - avail:.2f}s is missing")
            if strict:
                raise SystemExit(msg)
            warnings.append(msg)
            return False
        seg.ramp = ramp
        seg.src_out = seg.src_in + span
        seg.speed = span / seg.duration
        return True

    for i, seg in enumerate(segs):
        if seg.ramp is not None:
            if seg.is_still:
                warnings.append(f"shot {i + 1}: ramps need video; ignored on a photo")
                seg.ramp = None
                continue
            r, seg.ramp = seg.ramp, None
            apply(seg, r, strict=True, where=f"shot {i + 1}")

    if auto > 0:
        cands = []
        for i, seg in enumerate(segs):
            if (i == 0 or seg.is_still or seg.ramp is not None
                    or seg.duration < MIN_AUTO_SHOT
                    or abs(seg.speed - 1.0) > 0.02 or seg.trans_dur > 0):
                continue
            hit = pick_hit(seg)
            at = round(seg.timeline_start + hit, 3)
            score = grid.strength_at(at + music_start) if grid is not None else 0.0
            if any(abs(at - d) < 0.05 for d in drop_t):
                score += 1.0
            score += 0.8 * movement(seg)
            cands.append((score, i, hit))
        done = 0
        for score, i, hit in sorted(cands, reverse=True):
            if done >= auto:
                break
            seg = segs[i]
            preset = "bounce" if seg.duration >= 1.6 else "smash"
            if apply(seg, Ramp(preset, hit), strict=False, where=f"shot {i + 1}"):
                done += 1
    return warnings


# ---- punch-ins --------------------------------------------------------------

@dataclass
class Punches:
    zooms: list[tuple[float, float]] = field(default_factory=list)   # (time, amount)
    flashes: list[tuple[float, float]] = field(default_factory=list)


LEVELS = {
    #          every-n-beats  beat amp  downbeat amp  drop amp  flash
    "light": (0,              0.0,      0.025,        0.06,     0.0),
    "on":    (0,              0.0,      0.04,         0.09,     0.10),
    "heavy": (2,              0.03,     0.055,        0.12,     0.14),
}


def plan_punches(grid, music_start: float, duration: float, level: str) -> Punches:
    p = Punches()
    if level == "off" or grid is None or grid.beats.size == 0:
        return p
    every, a_beat, a_down, a_drop, flash = LEVELS[level]
    lo, hi = 0.05, duration - 0.15
    tl_beats = grid.beats - music_start
    tl_down = set(np.round(grid.downbeats - music_start, 3).tolist())
    tl_drops = drops(grid) - music_start
    tl_drops = tl_drops[(tl_drops >= lo) & (tl_drops <= hi)]
    for d in tl_drops:
        p.zooms.append((float(d), a_drop))
        if flash > 0:
            p.flashes.append((float(d), flash))
    first = int(np.searchsorted(grid.beats, music_start - 1e-6))
    for k, b in enumerate(tl_beats):
        if not (lo <= b <= hi) or any(abs(b - d) < 0.3 for d in tl_drops):
            continue
        if round(float(b), 3) in tl_down:
            p.zooms.append((float(b), a_down))
        elif every and (k - first) % every == 0 and a_beat > 0:
            p.zooms.append((float(b), a_beat))
    p.zooms.sort()
    return p


def pulse_sum(var: str, events: list[tuple[float, float]], *, tau: float,
              length: float, window: tuple[float, float] | None = None) -> str:
    """Sum of decaying pulses: jumps to `amount` at each event, eases out."""
    terms = []
    for t, amt in events:
        if window is not None and not (window[0] - length <= t <= window[1]):
            continue
        x = f"({var}-{t:.4f})"
        # max() keeps exp() finite before the event, where between() is 0 anyway
        terms.append(f"{amt:.4f}*between({x},0,{length})*exp(-max({x},0)/{tau})")
    return _balanced_sum(terms) if terms else ""
