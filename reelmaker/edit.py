"""The edit decision engine: pick shots, order them, and set per-shot treatment."""
from __future__ import annotations

import math
import random
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np

from .analyze import Candidate, ClipAnalysis, candidates
from .beats import BeatGrid, cut_plan
from .styles import Style


@dataclass
class Segment:
    src: Path
    src_in: float
    src_out: float
    timeline_start: float
    duration: float
    speed: float
    zoom_from: float
    zoom_to: float
    subject_x: float
    subject_y: float
    transition: str          # head effect name, or an xfade transition name
    trans_dur: float = 0.0   # >0 means a blended transition; shots must overlap
    lead_in: float = 0.0     # extra source before src_in, for the incoming blend
    tail_out: float = 0.0    # extra source after src_out, for the outgoing blend
    shot_start: float = 0.0
    shot_end: float = 0.0
    shake: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 30.0
    src_duration: float = 0.0
    label: str = ""
    is_hook: bool = False
    score: float = 0.0
    # manual framing from a shot list: zoom > 0 means "crop exactly here, this tight"
    frame_zoom: float = 0.0
    frame_y: float | None = None
    # composition
    horizon_y: float = 0.5
    horizon_conf: float = 0.0
    roll: float = 0.0
    face_conf: float = 0.0
    face_x: float = 0.5
    face_y: float = 0.5
    # travel features
    is_still: bool = False
    place: str = ""
    new_place: bool = False
    scene: str = "daylight"
    highlight_share: float = 0.0
    is_hdr: bool = False
    pan_from: float = 0.0    # Ken Burns drift, -1..1 of available headroom
    pan_to: float = 0.0
    ramp: object = None      # motion.Ramp: speed changes within the shot
    # per-clip look (shot lists): see LOOK_FORMAT in the Studio
    fx_enabled: bool = True          # False: no grade or look filters on this clip
    grade_mode: str = "auto"         # auto | off | custom
    grade_custom: dict | None = None # saturation, contrast, warmth, brightness
    blur_mode: str = "default"       # default (follow the reel) | auto | light | off
    frame_x: float | None = None     # crop centre set by hand (shot list x=), for the plan summary
    trans_locked: bool = False       # transition named in a shot list: never replaced automatically
    reverse: bool = False            # play the shot's footage backwards (shot list reverse=on)
    lut_enabled: bool = True         # the reel's film look (--lut) applies here (shot list lut=off: not)
    lut_path: Path | None = None     # this shot's own film look (shot list lut=name@strength)
    lut_strength: float = 1.0
    # base correction (16-bit, before the look): the clip's measured exposure fix,
    # whether it applies (shot list base=off), and hand nudges on top of it
    base_ev: float = 0.0             # automatic, stops (analysis)
    base_on: bool = True
    exposure_nudge: float = 0.0      # shot list exposure=+0.3 (stops)
    warmth_nudge: float = 0.0        # shot list warmth=+0.1 (log2 R/B)
    # orientation fix before anything else (shot list turn=/flip=): clockwise
    # quarter turns and a horizontal mirror, applied right after ffmpeg's own
    # autorotation. width/height above are already the turned picture's.
    turn: int = 0                    # 0, 90, 180, 270
    flip: bool = False
    # an empty slot of the reel (shot list GAP_NAME): no clip, pure black for its length;
    # is_still is set too, so a blend into or out of it has all the overlap it needs
    gap: bool = False


@dataclass
class EditPlan:
    segments: list[Segment]
    duration: float
    grid: BeatGrid | None
    style: Style
    places: list[str] = field(default_factory=list)

    def summary(self) -> str:
        lines = [
            f"{len(self.segments)} shots over {self.duration:.1f}s "
            f"(avg {self.duration / max(1, len(self.segments)):.2f}s/shot)"
        ]
        for i, s in enumerate(self.segments, 1):
            tag = " HOOK" if s.is_hook else ""
            sp = "" if abs(s.speed - 1.0) < 0.02 else f" {s.speed:.2f}x"
            if s.ramp is not None:
                hit = "" if s.ramp.hit is None else f"@{s.ramp.hit:.2f}"
                sp = f" ramp:{s.ramp.preset}{hit} {s.ramp.fast:g}>{s.ramp.slow:g}x"
            kind = "black" if s.gap else "photo" if s.is_still else "video"
            place = f" [{s.place}]" if s.place else ""
            mark = "*" if s.new_place else " "
            # Per-shot settings from a shot list, shown only when not the default,
            # so a plan can be checked against the list it came from.
            extra = []
            if s.frame_x is not None:
                extra.append(f"x{s.frame_x:.2f}")
            if s.frame_y is not None:
                extra.append(f"y{s.frame_y:.2f}")
            if s.frame_zoom > 0:
                extra.append(f"s{s.frame_zoom:.2f}")
            if not s.fx_enabled:
                extra.append("fx:off")
            if s.grade_mode != "auto":
                g = ""
                if s.grade_mode == "custom" and s.grade_custom:
                    g = "(" + ",".join(f"{k[:3]}{v:g}" for k, v in sorted(s.grade_custom.items())) + ")"
                extra.append(f"grade:{s.grade_mode}{g}")
            if s.blur_mode != "default":
                extra.append(f"blur:{s.blur_mode}")
            if s.reverse:
                extra.append("reversed")
            if s.lut_path is not None:
                extra.append(f"lut:{s.lut_path.stem}@{s.lut_strength:g}" if s.lut_strength > 0.005 else "lut:off")
            elif not s.lut_enabled:
                extra.append("lut:off")
            if not s.base_on:
                extra.append("base:off")
            elif abs(s.base_ev) >= 0.01:
                extra.append(f"ev{s.base_ev:+.2f}")
            if abs(s.exposure_nudge) >= 0.005:
                extra.append(f"exposure{s.exposure_nudge:+g}")
            if abs(s.warmth_nudge) >= 0.005:
                extra.append(f"warmth{s.warmth_nudge:+g}")
            if s.turn:
                extra.append(f"turn{s.turn}")
            if s.flip:
                extra.append("flip:h")
            if s.gap:
                extra = []                # nothing applies to an empty slot: its look switches are not news
            extra_txt = (" " + " ".join(extra)) if extra else ""
            lines.append(
                f" {mark}{i:2d}. {s.timeline_start:6.2f}s +{s.duration:4.2f}s  "
                f"{(s.label or s.src.name)[:20]:20s} @{s.src_in:5.2f}s {kind} {s.transition:10s}"
                f"{('%.2f' % s.trans_dur) if s.trans_dur else '    ':>5s}"
                f" z{s.zoom_from:.2f}>{s.zoom_to:.2f} {s.scene:9s}{sp}{extra_txt}{place}{tag}"
            )
        return "\n".join(lines)


def _pick(pool: list[Candidate], need_src: float, used: dict[Path, float],
          last_src: Path | None, taken: list[tuple[Path, float, float]],
          clip_budget: float, margin: float = 0.0,
          after: tuple | None = None) -> Candidate | None:
    """margin: spare source a blended transition will need either side, so shots
    with room to lend are preferred over shots that would be consumed whole.

    after: in chronological mode, the point on the journey already reached, as a
    _moment() key. A long handheld take is often its own reveal, so playing its
    moments out of order undoes the very thing chronological ordering is for.
    """
    best, best_val = None, -1e9
    for c in pool:
        if after is not None and \
                _moment(c.clip, c.window(need_src)[0]) < _moment_back(after, 0.05):
            continue
        span = c.shot_end - c.shot_start
        if span < need_src * 0.85:
            continue
        roomy = span >= need_src + 2 * margin
        s, e = c.window(need_src)
        clash = any(
            p == c.clip.path and s < oe - 0.15 and e > os + 0.15
            for p, os, oe in taken
        )
        if clash:
            continue
        val = c.score + c.bias
        if last_src is not None and c.clip.path == last_src:
            val -= 0.30
        if used.get(c.clip.path, 0.0) > clip_budget:
            val -= 0.45
        if margin > 0 and not roomy:
            val -= 0.12          # usable, but leaves nothing for a transition
        if best_val < val:
            best, best_val = c, val
    return best


def _chronological_sequence(analyses: list[ClipAnalysis]) -> list[ClipAnalysis]:
    return sorted(analyses, key=lambda a: (a.capture_time, a.path.name))


def _moment(clip: ClipAnalysis, t: float) -> tuple[float, str, float]:
    """Where a point in a clip falls on the journey. Offsets inside a clip are
    only comparable within that clip; across clips the capture time decides."""
    return (clip.capture_time, clip.path.name, t)


def _moment_back(m: tuple[float, str, float], dt_: float) -> tuple[float, str, float]:
    return (m[0], m[1], m[2] - dt_)


def _make_segment(chosen: Candidate, src_in: float, src_out: float, *,
                  timeline_start: float, speed: float, zoom: tuple[float, float],
                  transition: str, shake: float, style: Style,
                  is_hook: bool = False, new_place: bool = False,
                  pan: tuple[float, float] = (0.0, 0.0)) -> Segment:
    clip = chosen.clip
    hz_y, hz_roll, hz_conf = clip.horizon.at(src_in, src_out)
    f_x, f_y, f_conf = clip.face.at(src_in, src_out)
    return Segment(
        src=clip.path, src_in=src_in, src_out=src_out,
        timeline_start=timeline_start, duration=(src_out - src_in) / speed, speed=speed,
        zoom_from=zoom[0], zoom_to=zoom[1],
        subject_x=chosen.subject_x, subject_y=chosen.subject_y,
        transition=transition, shake=shake,
        shot_start=chosen.shot_start, shot_end=chosen.shot_end,
        width=clip.info.width, height=clip.info.height, fps=clip.info.fps,
        src_duration=clip.info.duration, label=clip.label,
        is_hook=is_hook, score=chosen.score,
        horizon_y=hz_y, horizon_conf=hz_conf, roll=hz_roll, face_conf=f_conf,
        face_x=f_x, face_y=f_y,
        is_still=clip.is_still, place=clip.place, new_place=new_place,
        scene=clip.colour.label, highlight_share=clip.colour.highlight_share,
        is_hdr=clip.info.is_hdr,
        pan_from=pan[0], pan_to=pan[1],
        base_ev=float(getattr(clip.colour, "base_ev", 0.0)),
        turn=int(getattr(clip, "turn", 0)), flip=bool(getattr(clip, "flip", False)),
    )


def _place_sequence(analyses: list[ClipAnalysis]) -> list[str]:
    """Distinct places, in the order they were first visited."""
    seq: list[str] = []
    for a in _chronological_sequence(analyses):
        key = a.place or ""
        if key not in seq:
            seq.append(key)
    return seq


def _allocate(n_slots: int, weights: list[float]) -> list[int]:
    """Largest-remainder split of n_slots across weights, at least one each."""
    k = len(weights)
    if k == 0:
        return []
    if n_slots <= k:
        # Fewer shots than stops: spread them over the whole journey, first and
        # last stop included. Giving them to the first n stops ends the story
        # partway through and never reaches the destination.
        counts = [0] * k
        if n_slots == 1:
            counts[0] = 1
        for i in range(n_slots if n_slots > 1 else 0):
            counts[round(i * (k - 1) / (n_slots - 1))] = 1
        return counts
    total = sum(weights) or 1.0
    exact = [w / total * (n_slots - k) for w in weights]
    counts = [1 + int(e) for e in exact]
    rem = n_slots - sum(counts)
    order = sorted(range(k), key=lambda i: exact[i] - int(exact[i]), reverse=True)
    for i in range(rem):
        counts[order[i % k]] += 1
    return counts


def _assign_transitions(segments: list[Segment], style: Style, *, enabled: bool) -> None:
    """Promote some hard cuts to blended transitions, overlapping the shots.

    The cut itself stays on its beat: the blend is centred on it, so each shot
    lends half the transition's length from its own spare material. Where a shot
    has no material to spare the transition is shortened, and dropped entirely
    if what is left would be too brief to read.
    """
    if not enabled or not style.xfade_pool or style.xfade_every <= 0:
        return
    picked = 0
    for i in range(1, len(segments)):
        seg, prev = segments[i], segments[i - 1]
        if seg.new_place:
            continue                      # location changes keep their whip
        if seg.trans_locked or seg.trans_dur > 0:
            continue                      # an explicit choice (shot list) is never overwritten
        if i % style.xfade_every != 0:
            continue
        name = style.xfade_pool[picked % len(style.xfade_pool)]
        if _blend(prev, seg, name, style.xfade_dur):
            picked += 1


def _blend(prev: Segment, seg: Segment, name: str, want: float) -> bool:
    """Overlap two shots for a blended transition centred on their cut.

    Each shot lends half the blend from its own spare source. The blend is
    shortened to fit what is there, and refused if under 0.16 s would be left.
    """
    half = min(want, prev.duration * 0.6, seg.duration * 0.6) / 2
    # Spare material either side, measured in timeline seconds. A ramped shot
    # lends its overlap at the speed at that edge of the ramp, not its average.
    from . import motion
    out_speed = motion.keyframes(prev.ramp, prev.duration)[-1][1] if prev.ramp is not None else prev.speed
    in_speed = motion.keyframes(seg.ramp, seg.duration)[0][1] if seg.ramp is not None else seg.speed
    tail_room = max(0.0, min(prev.shot_end, prev.src_duration) - prev.src_out) / max(out_speed, 1e-6)
    lead_room = max(0.0, seg.src_in - max(seg.shot_start, 0.0)) / max(in_speed, 1e-6)
    # A reversed shot plays its footage backwards: what follows its last frame
    # is the source before its in-point, and what precedes its first frame is
    # the source after its out-point.
    if prev.reverse:
        tail_room = max(0.0, prev.src_in - max(prev.shot_start, 0.0)) / max(out_speed, 1e-6)
    if seg.reverse:
        lead_room = max(0.0, min(seg.shot_end, seg.src_duration) - seg.src_out) / max(in_speed, 1e-6)
    # A photo is the same frame for as long as it is needed: it can lend any amount.
    if prev.is_still:
        tail_room = float("inf")
    if seg.is_still:
        lead_room = float("inf")
    half = min(half, tail_room - prev.tail_out, lead_room - seg.lead_in)
    # Too brief to read below 0.16 s - unless the style asks for that short a
    # blend (hype's 0.12 s), which then plays at its full length.
    if half < min(0.08, want / 2) - 1e-9:
        return False
    seg.transition = name
    seg.trans_dur = half * 2
    prev.tail_out += half
    seg.lead_in += half
    return True


def build_plan(analyses: list[ClipAnalysis], grid: BeatGrid | None, style: Style,
               *, duration: float, seed: int = 0, hook_clip: Path | None = None,
               order: str = "score", xfade: bool = True,
               hook_at: float | None = None,
               music_start: float | None = None) -> EditPlan:
    """music_start: where in the track the reel's music begins. Given, the plan is
    built in played time - cuts, downbeat flashes and slow-motion slots follow the
    part of the song that plays. None keeps the old behaviour: the reel opens on
    the track's first detected beat, which only lines up when the music is later
    started on a beat."""
    rng = random.Random(seed)

    if grid is None or grid.beats.size < 4:
        empty = np.zeros(0)
        grid_for_cuts = BeatGrid(110.0, empty, empty, empty, empty, empty, duration)
        beat_grid = grid
    elif music_start is not None:
        # Shift the whole grid so 0 is the first played moment of the music.
        grid_for_cuts = replace(
            grid, beats=grid.beats - music_start, downbeats=grid.downbeats - music_start,
            env_times=grid.env_times - music_start, sections=grid.sections - music_start)
        beat_grid = grid_for_cuts
    else:
        grid_for_cuts = beat_grid = grid
    slots = cut_plan(grid_for_cuts, duration, beats_per_cut=style.beats_per_cut)
    if not slots:
        raise SystemExit("Could not build a cut plan - check the music track and duration.")
    if music_start is not None and slots[0][0] > 0:
        # The opening shot starts with the music, before its first beat; every
        # later cut stays on a beat of the music as heard.
        slots[0] = (0.0, slots[0][1])
    origin = slots[0][0]          # grid time of the plan's 0 s

    rhythm = slots[:-1] if len(slots) > 1 else slots
    MIN_SLOT = max(0.30, 0.55 * min(e - s for s, e in rhythm))

    # A photo carries no motion of its own, so it needs longer on screen than a
    # video shot before the viewer has read it. The more of the reel is stills,
    # the higher the floor - which in turn means fewer, longer cuts.
    still_share = (sum(1 for a in analyses if a.is_still) / len(analyses)) if analyses else 0.0
    if still_share > 0.5:
        MIN_SLOT = max(MIN_SLOT, 0.6 + 0.8 * still_share)

    s0, e0 = slots[0]
    if style.hold_first > 0 and len(slots) > 1:
        # Hold the hook by whole beats: a fixed number of seconds moved the
        # first cut off the beat (0.2 s at 120 BPM put it between two kicks).
        # The shot after the hook must keep at least MIN_SLOT, or the merge
        # below folds it into the hook and the hold doubles; hold fewer beats
        # (none at all if even one does not fit) instead.
        period = grid_for_cuts.beat_period
        for k in range(max(1, int(round(style.hold_first / period))), 0, -1):
            new_e = e0 + k * period
            if grid_for_cuts.beats.size:
                new_e = grid_for_cuts.snap(new_e)
            rest = [(s, e) for s, e in slots[1:] if e > new_e + 0.05]
            if rest and new_e > e0 and (rest[0][1] - new_e >= MIN_SLOT
                                        or abs(rest[0][0] - new_e) < 0.05):
                rest[0] = (new_e, rest[0][1])
                slots = [(s0, new_e)] + rest
                break

    merged: list[tuple[float, float]] = []
    for s, e in slots:
        if merged and e - s < MIN_SLOT:
            merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))
    while len(merged) > 1 and merged[-1][1] - merged[-1][0] < MIN_SLOT:
        merged[-2] = (merged[-2][0], merged[-1][1])
        merged.pop()
    slots = merged

    min_slot = min(e - s for s, e in slots)
    max_slot = max(e - s for s, e in slots)
    longest_shot = max((e - s for a in analyses for s, e in a.shots), default=min_slot)

    pool: list[Candidate] = []
    for want in (min(MIN_SLOT, longest_shot * 0.9), 0.3):
        want = max(0.3, want)
        pool = []
        for a in analyses:
            pool += candidates(a, min_len=want, max_len=max(want, max_slot * 1.25))
        if pool:
            break
    if not pool:
        raise SystemExit("No usable footage found - clips may be too short or unreadable.")
    if seed:
        for c in pool:
            c.bias = rng.uniform(-0.09, 0.09)
    pool.sort(key=lambda c: c.score + c.bias, reverse=True)

    # Chronological mode walks the journey: slots are shared out between places in
    # visit order, and a slot may only ever fall forward to a later place, never back.
    by_place: dict[str, list[Candidate]] = {}
    by_clip: dict[Path, list[Candidate]] = {}
    for c in pool:
        by_place.setdefault(c.clip.place or "", []).append(c)
        by_clip.setdefault(c.clip.path, []).append(c)

    # Per-slot scope, plus the forward-only chain to fall back through.
    slot_scope: list[list[Candidate]] = []
    slot_chain: list[list[list[Candidate]]] = []
    slot_place: list[str] = []
    place_seq: list[str] = []
    tail_pool: list[Candidate] = pool

    if order == "chronological":
        place_seq = [q for q in _place_sequence(analyses) if by_place.get(q)]
        # Each place is one unit; with a single place, that unit is the whole
        # shoot. Its candidates are put in journey order - capture time first,
        # then position inside the clip - and its slots take consecutive runs of
        # that order. Banding on in-clip offsets instead would interleave clips:
        # 1 s into a 12:27 take landed before 5 s into a 10:00 one.
        def journey(c: Candidate) -> tuple[float, str, float]:
            return _moment(c.clip, c.start)

        unit_pools = [sorted(by_place[q], key=journey) for q in place_seq]
        unit_place = list(place_seq)
        weights = [sum(a.info.duration for a in analyses
                       if (a.place or "") == q) or 1.0 for q in place_seq]

        # A forced opening shot takes slot 0 for itself. Sharing out every slot
        # and then letting the hook overwrite slot 0 silently removed the first
        # stop's only shot - the start of the story - from short reels.
        hook_pool = ([c for c in pool if c.clip.path.resolve() == hook_clip.resolve()]
                     if hook_clip is not None else [])
        if hook_pool and unit_pools:
            slot_scope.append(hook_pool)
            slot_chain.append([hook_pool] + unit_pools)
            slot_place.append(hook_pool[0].clip.place or "")
        if unit_pools:
            for i, cnt in enumerate(_allocate(len(slots) - len(slot_scope), weights)):
                pool_i = unit_pools[i]
                later = unit_pools[i + 1:]
                if cnt > 1 and pool_i:
                    n = len(pool_i)
                    for j in range(cnt):
                        lo, hi = j * n // cnt, (j + 1) * n // cnt
                        band = pool_i[lo:hi] or pool_i
                        rest = pool_i[hi:]
                        slot_scope.append(band)
                        slot_chain.append([band] + ([rest] if rest else []) + later)
                else:
                    slot_scope += [pool_i] * cnt
                    slot_chain += [[pool_i] + later] * cnt
                slot_place += [unit_place[i]] * cnt
            while len(slot_scope) < len(slots):
                slot_scope.append(slot_scope[-1] if slot_scope else unit_pools[-1])
                slot_place.append(unit_place[-1])
                slot_chain.append(slot_chain[-1] if slot_chain else [unit_pools[-1]])
            slot_scope, slot_place = slot_scope[:len(slots)], slot_place[:len(slots)]
            slot_chain = slot_chain[:len(slots)]
            # Topping up must continue the story, not restart it: draw from the
            # last band, which is the end of the last clip.
            tail_pool = slot_scope[-1] if slot_scope else unit_pools[-1]

    total_slot_time = sum(e - s for s, e in slots)
    clip_budget = total_slot_time / max(1, len(analyses)) * 1.6

    slow_slots: set[int] = set()
    if style.slowmo_count and len(slots) > 3:
        ranked = sorted(range(1, len(slots)),
                        key=lambda i: (beat_grid.strength_at(slots[i][0]) if beat_grid else 0.0, i),
                        reverse=True)
        slow_slots = set(ranked[: style.slowmo_count])

    # Spare source each shot should ideally keep for a blended transition.
    trans_margin = (style.xfade_dur / 2 if (xfade and style.xfade_pool
                                            and style.xfade_every > 0) else 0.0)

    # One forward cursor for the whole reel, plus how far each take has played.
    # A cursor per band let the next band (or a window sliding inside its shot)
    # replay an earlier moment of a take already on screen.
    journey_at: tuple[float, str, float] | None = None
    reached_in: dict[Path, float] = {}

    def no_rewind(cands: list[Candidate], want: float) -> list[Candidate]:
        if not slot_scope:
            return cands
        return [c for c in cands if c.clip.is_still
                or c.window(want)[0] >= reached_in.get(c.clip.path, -1.0) - 0.05]

    segments: list[Segment] = []
    used: dict[Path, float] = {}
    taken: list[tuple[Path, float, float]] = []
    last_src: Path | None = None
    last_place: str | None = None
    place_run = 0

    for idx, (slot_start, slot_end) in enumerate(slots):
        slot_len = slot_end - slot_start
        speed = style.slowmo_rate if idx in slow_slots else 1.0
        need_src = slot_len * speed

        # Which part of the footage may this slot draw from?
        if slot_scope:
            scoped, forward = slot_scope[idx], slot_chain[idx]
            # Keep moving forward through the journey.
            cursor = journey_at
        else:
            scoped, forward, cursor = pool, [], None

        chosen: Candidate | None = None
        if idx == 0 and hook_clip is not None:
            forced = [c for c in pool if c.clip.path.resolve() == hook_clip.resolve()]
            if forced and hook_at is not None:
                # Open on a specific moment, not merely the best moment in that
                # clip - a hero beat is usually not the highest-scoring window.
                inside = [c for c in forced if c.shot_start - 0.3 <= hook_at < c.shot_end]
                pick_from = inside or forced
                chosen = min(pick_from, key=lambda c: abs(c.shot_start - hook_at))
            elif forced:
                chosen = _pick(forced, need_src, used, None, taken, clip_budget)
                if chosen is None:
                    # No shot in it fills the opening slot: open on its longest
                    # one, cut to whole beats, rather than quietly on another clip.
                    chosen = max(forced, key=lambda c: c.shot_end - c.shot_start)
                    print(f"  note: --hook-clip {hook_clip.name}: its longest shot is "
                          f"{chosen.shot_end - chosen.shot_start:.2f}s, shorter than the "
                          f"{slot_len:.2f}s opening; the hook is shortened", file=sys.stderr)
        if chosen is None:
            chosen = _pick(scoped, need_src, used, last_src, taken, clip_budget,
                           margin=trans_margin, after=cursor)
            if chosen is None and cursor is not None:
                chosen = _pick(no_rewind(scoped, need_src), need_src, used, last_src, taken,
                               clip_budget, margin=trans_margin)
        if chosen is None and scoped:
            # Nothing long enough here: take a shorter piece of this place rather
            # than jumping to another one and breaking the journey.
            for shrink in (0.75, 0.5, 0.35):
                want_src = max(MIN_SLOT, need_src * shrink)
                chosen = _pick(no_rewind(scoped, want_src), want_src, used,
                               last_src, taken, clip_budget)
                if chosen is not None:
                    src_try = chosen.window(max(MIN_SLOT, need_src * shrink))
                    need_src = src_try[1] - src_try[0]
                    break
        if chosen is None and forward:
            for nxt in forward[1:]:
                chosen = _pick(no_rewind(nxt, need_src), need_src, used, last_src, taken, clip_budget)
                if chosen is not None:
                    break
        if chosen is None and not slot_scope and style.speedup_rate > 1.0:
            speed = style.speedup_rate
            need_src = slot_len * speed
            chosen = _pick(pool, need_src, used, last_src, taken, clip_budget)
        if chosen is None and not slot_scope:
            chosen = _pick(pool, min(need_src, 0.4), used, None, taken, 1e9)
        if chosen is None:
            continue

        if idx == 0 and hook_at is not None and hook_clip is not None \
                and chosen.clip.path.resolve() == hook_clip.resolve():
            # The user named this moment, so the clip is the only limit; a
            # detected shot boundary here is as likely to be a fast pan.
            lo = 0.0
            hi = chosen.clip.info.duration
            src_in = min(max(hook_at, lo), max(lo, hi - 0.2))
            src_out = min(src_in + need_src, hi)
        else:
            src_in, src_out = chosen.window(need_src)
        if src_out - src_in < need_src - 0.01 and grid_for_cuts.beats.size:
            # A shot shorter than its slot moves every later cut by what it gave
            # up; give up whole beats so those cuts stay on the beat.
            period = grid_for_cuts.beat_period
            whole = np.floor((src_out - src_in) / speed / period + 1e-6) * period
            if whole >= max(period, MIN_SLOT * 0.9):
                src_out = src_in + whole * speed
        if src_out - src_in <= 0.05:
            continue

        place = chosen.clip.place
        # A location change is only worth signposting when the previous location
        # actually held for a shot or two. In score order the places interleave
        # constantly, and whipping on every shot reads as a nervous tic.
        new_place = (bool(place) and place != last_place and last_place is not None
                     and place_run >= 2)

        z0, z1 = style.zoom_range
        if style.zoom_mode == "none":
            zf = zt = 1.0
        elif style.zoom_mode == "in":
            zf, zt = z0, z1
        elif style.zoom_mode == "out":
            zf, zt = z1, z0
        else:
            zf, zt = (z0, z1) if idx % 2 == 0 else (z1, z0)
        if idx in slow_slots:
            zf, zt = 1.0, max(z1, 1.0 + (z1 - 1.0) * 1.4)

        pan = (0.0, 0.0)
        if chosen.clip.is_still:
            # Ken Burns: a photo needs the move that a video shot already has.
            span = (z1 - 1.0) * 1.8 + 0.10
            zf, zt = 1.0, 1.0 + span
            drift = 0.55 if idx % 2 == 0 else -0.55
            pan = (-drift * 0.5, drift * 0.5)

        if style.transition == "mixed":
            trans = ["flash", "cut", "whip" if style.whip_pan else "cut", "dip"][idx % 4]
        else:
            trans = style.transition
        if idx == 0:
            trans = "cut"
        elif beat_grid is not None and beat_grid.is_downbeat(slot_start) \
                and style.transition in ("flash", "mixed"):
            trans = "flash"       # a dip style keeps its dip: a white flash is not its grammar
        if new_place:
            trans = "whip"        # the location change is the thing to signpost

        shake = 0.0
        if style.shake and beat_grid is not None and beat_grid.strength_at(slot_start) > 0.55:
            shake = style.shake * rng.uniform(0.7, 1.0)
        if chosen.clip.is_still:
            shake = 0.0

        segments.append(_make_segment(
            chosen, src_in, src_out, timeline_start=slot_start, speed=speed,
            zoom=(zf, zt), transition=trans, shake=shake, style=style,
            is_hook=(idx == 0), new_place=new_place, pan=pan,
        ))
        used[chosen.clip.path] = used.get(chosen.clip.path, 0.0) + segments[-1].duration
        taken.append((chosen.clip.path, src_in, src_out))
        if slot_scope:
            here = _moment(chosen.clip, src_out)
            journey_at = here if journey_at is None else max(journey_at, here)
            reached_in[chosen.clip.path] = max(reached_in.get(chosen.clip.path, 0.0), src_out)
        last_src = chosen.clip.path
        place_run = place_run + 1 if place == last_place else 1
        last_place = place or last_place

    # Fold any shot too short to read into the one before it.
    i = len(segments) - 1
    while i > 0:
        seg = segments[i]
        if seg.duration >= MIN_SLOT:
            i -= 1
            continue
        prev = segments[i - 1]
        if seg.new_place:        # never drop the shot that introduces a location
            i -= 1
            continue
        grow = min(seg.duration * prev.speed, max(0.0, prev.src_duration - prev.src_out))
        prev.src_out += grow
        prev.duration += grow / prev.speed
        segments.pop(i)
        i -= 1

    # Top up to the target length if the rhythm could not fill it.
    filled = sum(seg.duration for seg in segments)
    trim_undo = None
    if filled < duration - 0.35 and segments and grid_for_cuts.beats.size:
        # The last slot ends at the reel's length, not on a beat; once shots
        # came up short that end becomes a cut. End it on the beat before, so
        # the top-up shot starts on the beat too.
        last = segments[-1]
        before = grid_for_cuts.beats[grid_for_cuts.beats <= origin + filled + 0.005]
        cut = (origin + filled - before[-1]) if before.size else 0.0
        if 0.005 < cut < grid_for_cuts.beat_period and last.duration - cut >= MIN_SLOT:
            last.duration -= cut
            last.src_out -= cut * last.speed
            filled -= cut
            trim_undo = (last, cut, len(segments))
    guard = 0
    while filled < duration - 0.35 and guard < 60:
        guard += 1
        need = max(MIN_SLOT, min(max_slot, duration - filled))
        # Keep going forward: an extra shot should continue the reel, not jump
        # back to a moment the viewer has already passed.
        tail_after = None
        if order == "chronological" and tail_pool and segments:
            clip_of = {a.path: a for a in analyses}
            tail_after = max(_moment(clip_of[sg.src], sg.src_out)
                             for sg in segments if sg.src in clip_of)
        chosen = _pick(tail_pool, need, used, last_src, taken, clip_budget,
                       after=tail_after)
        fallback_tail, fallback_pool = tail_pool, pool
        if order == "chronological":
            # Nothing left further on. Stepping back to another clip is mild;
            # replaying an earlier moment of a clip already on screen reads as
            # a glitch (17.5 s, then 16.5 s of the same take), so never do that.
            reached: dict[Path, float] = {}
            for sg in segments:
                reached[sg.src] = max(reached.get(sg.src, 0.0), sg.src_out)

            def no_rewind(cands: list[Candidate], want: float) -> list[Candidate]:
                return [c for c in cands
                        if c.window(want)[0] >= reached.get(c.clip.path, -1.0) - 0.05]
            fallback_tail = no_rewind(tail_pool, need)
            fallback_pool = no_rewind(pool, MIN_SLOT)
        if chosen is None:
            chosen = _pick(fallback_tail, need, used, last_src, taken, clip_budget)
        if chosen is None:
            chosen = _pick(fallback_tail, MIN_SLOT, used, last_src, taken, 1e9)
        if chosen is None and tail_pool is not pool:
            chosen = _pick(fallback_pool, MIN_SLOT, used, last_src, taken, 1e9)
        if chosen is None and trim_undo is not None and len(segments) == trim_undo[2]:
            # The beat trim made the gap too long for any shot left: give the
            # time back to the last shot and look again for the shorter gap.
            last, cut, _ = trim_undo
            last.duration += cut
            last.src_out += cut * last.speed
            filled += cut
            trim_undo = None
            continue
        if chosen is None:
            break
        src_in, src_out = chosen.window(need)
        if order == "chronological" and not chosen.clip.is_still \
                and src_in < reached.get(chosen.clip.path, -1.0) - 0.05:
            # picked for a shorter window; the longer one slid back over a
            # moment already played, so start where the take left off
            src_in = reached[chosen.clip.path]
            src_out = min(chosen.shot_end, chosen.clip.info.duration, src_in + need)
        if src_out - src_in < 0.2:
            break
        idx = len(segments)
        z0, z1 = style.zoom_range
        zf, zt = (z0, z1) if idx % 2 == 0 else (z1, z0)
        pan = (0.0, 0.0)
        if chosen.clip.is_still:
            zf, zt = 1.0, 1.0 + (z1 - 1.0) * 1.8 + 0.10
            pan = (-0.28, 0.28)
        place = chosen.clip.place
        new_place = bool(place) and place != last_place and last_place is not None
        segments.append(_make_segment(
            chosen, src_in, src_out, timeline_start=filled, speed=1.0,
            zoom=(zf, zt),
            transition="whip" if new_place else
                       ("cut" if style.transition in ("cut", "mixed") else style.transition),
            shake=0.0, style=style, new_place=new_place, pan=pan,
        ))
        used[chosen.clip.path] = used.get(chosen.clip.path, 0.0) + segments[-1].duration
        taken.append((chosen.clip.path, src_in, src_out))
        last_src = chosen.clip.path
        last_place = place or last_place
        filled += segments[-1].duration

    _assign_transitions(segments, style, enabled=xfade)

    t = 0.0
    for seg in segments:
        seg.timeline_start = t
        t += seg.duration

    places: list[str] = []
    for seg in segments:
        if seg.place and (not places or places[-1] != seg.place):
            places.append(seg.place)

    return EditPlan(segments=segments, duration=t, grid=grid, style=style, places=places)


def add_loop_tail(plan: EditPlan, dur: float = 0.8) -> None:
    """Dissolve the end of the reel back into its opening frames.

    The appended shot is all lead-in: it sits under the last `dur` seconds as
    the blend's overlap (the renderer places a shot's lead-in before its
    timeline position), so it adds nothing to the running time - the reel
    simply ends where it began. Its own length is a token millisecond; with
    the whole fade as its own length it was placed after the reel's end and
    trimmed away, so --loop rendered no dissolve at all.
    """
    if not plan.segments or plan.duration <= dur * 2:
        return
    first = plan.segments[0]
    span = dur * first.speed
    # Play the footage just before the opening, so the fade ends on the very
    # frame the reel starts with. Playing it from the opening onwards ended the
    # loop 0.8 s into the first shot, and the restart jumped back.
    room = first.src_in - max(first.shot_start, 0.0)
    tail_speed = first.speed
    if first.is_still:
        room = span
    elif first.shot_start <= 1e-3 and room < span:
        # The opening is near the clip's own start: the renderer holds the
        # clip's first frame for the lead-in the file cannot supply, so the
        # fade still ends on the opening frame.
        room = span
    elif 0.05 * first.speed <= room < 0.2 * first.speed:
        # A sliver before the opening (it starts just after a camera cut):
        # stretch it, down to quarter speed, rather than end the loop on a
        # later frame than the one the reel opens with.
        tail_speed = max(0.25 * first.speed, room / dur)
        span = room
        dur = room / tail_speed
    if room >= min(span, 0.2 * first.speed) or tail_speed != first.speed:
        span = min(span, room)
        dur = span / max(tail_speed, 1e-6)
        src_in, src_out = first.src_in - span, first.src_in
        # the push and drift run into the opening values, not on from them
        k = dur / max(first.duration, 1e-6)
        zoom = (max(1.0, first.zoom_from - (first.zoom_to - first.zoom_from) * k), first.zoom_from)
        pan = (min(1.0, max(-1.0, first.pan_from - (first.pan_to - first.pan_from) * k)), first.pan_from)
    else:
        # nothing before the opening in this shot: fade into it from its start
        if not first.is_still and (first.src_in + span) > min(first.shot_end or 1e9,
                                                              first.src_duration or 1e9):
            span = max(0.0, min(first.shot_end or 1e9, first.src_duration or 1e9) - first.src_in)
            dur = span / max(first.speed, 1e-6)
        src_in, src_out = first.src_in, first.src_in + span
        zoom = (first.zoom_from, first.zoom_to)
        pan = (first.pan_from, first.pan_to)
    if dur < 0.2:
        return
    token = 0.001
    tail = replace(
        first,
        src_in=src_out, src_out=src_out + token * tail_speed, speed=tail_speed,
        timeline_start=plan.duration, duration=token,
        zoom_from=zoom[0], zoom_to=zoom[1], pan_from=pan[0], pan_to=pan[1],
        lead_in=dur, tail_out=0.0,
        transition="fade", trans_dur=dur,     # a crossfade; xfade's dissolve dithers
        is_hook=False, new_place=False, shake=0.0, ramp=None, trans_locked=True,
    )
    plan.segments.append(tail)


# ---- hand-written shot lists ------------------------------------------------

LUT_DIR = Path(__file__).resolve().parent / "luts"


def bundled_luts() -> list[str]:
    return sorted(p.stem for p in LUT_DIR.glob("*.cube"))


def resolve_lut(name: str, where: str, base: Path | None = None) -> Path:
    """A film look by its bundled name (velvia_50, ...) or a path to a .cube file
    (relative paths from the shot list's folder; no spaces, as values cannot be quoted)."""
    p = Path(name)
    if p.suffix.lower() == ".cube":
        for c in ([p] if p.is_absolute() else [Path(base) / p] if base is not None else []) + [p]:
            if c.exists():
                return c.resolve()
    b = LUT_DIR / f"{name}.cube"
    if name and b.exists():
        return b
    raise SystemExit(f"{where}: unknown film look {name!r}; bundled: {', '.join(bundled_luts())}, "
                     "or a path to a .cube file")


@dataclass
class ShotSpec:
    """One line of a --shots file."""
    name: str
    src_in: float
    duration: float              # seconds on the timeline
    speed: float = 1.0
    x: float | None = None       # horizontal crop centre, 0..1 of the source
    y: float | None = None       # vertical crop centre, 0..1 of the source
    scale: float | None = None   # frame zoom: 1 = widest 9:16 window, 2 = half its width and height
    zoom: bool = True            # the style's slow push; off holds the frame still
    transition: str = "cut"      # into this shot
    trans_set: bool = False      # trans= given: automatic transitions leave it alone
    ramp: object = None          # motion.Ramp
    fx: bool = True              # fx=off: no filters on this clip
    grade: str = "auto"          # grade=auto|off|custom
    gcustom: dict = field(default_factory=dict)   # gsat= gcon= gwarm= gbri=
    blur: str = "default"        # blur=auto|light|off
    reverse: bool = False        # reverse=on: the footage plays backwards
    lut: bool = True             # lut=off: the reel's film look skips this shot
    lut_path: Path | None = None # lut=name[@strength]: this shot's own film look
    lut_strength: float = 1.0
    base: bool = True            # base=off: no automatic base correction on this shot
    exposure: float = 0.0        # exposure=+0.3: stops, on top of the automatic correction
    warmth: float = 0.0          # warmth=+0.1: log2 of the red/blue ratio (+ warmer)
    kb: str | None = None        # kb=in|out|left|right: a photo's Ken Burns move (None: the default)
    turn: int = 0                # turn=90|180|270: clockwise quarter turns after autorotation
    flip: bool = False           # flip=h: mirror left-right (after the turn)
    gap: bool = False            # an empty slot (GAP_NAME): black for its duration, no clip
    line: int = 0


# The reserved shot-list name of an empty slot: `@black  0  1.2000  [trans=...]` is a shot
# with no clip that plays pure black for its duration (the Studio's "Delete from reel").
# Unquoted only: a file really named "@black" can still be listed as "@black".
GAP_NAME = "@black"
GAP_LABEL = "(empty: black)"


# Ken Burns moves a shot list can ask of a photo (kb=). "left"/"right" is where the
# view travels: kb=left starts on the right of the frame and ends on its left.
KB_MOVES = ("in", "out", "left", "right")
KB_PAN = 0.55                # a left/right move's reach, -1..1 of the zoomed headroom
TURNS = ("0", "90", "180", "270")   # turn= values, clockwise degrees

# grade key -> (custom grade field, lowest, highest). The limits are ffmpeg's
# (eq saturation/contrast/brightness, colorbalance), past which a render fails.
GRADE_KEYS = {"gsat": ("saturation", 0.0, 3.0), "gcon": ("contrast", -1000.0, 1000.0),
              "gwarm": ("warmth", -1.0, 1.0), "gbri": ("brightness", -1.0, 1.0)}


def _transition_name(val: str, where: str, warn) -> str:
    """A transition name from a shot list, checked against the catalogue."""
    from . import vfx
    name = val.lower()
    if name == "dissolve":
        # xfade's dissolve is a per-pixel dither, not a crossfade (see CLAUDE.md)
        warn("trans=dissolve plays as fade, the real crossfade")
        return "fade"
    if name not in vfx.ALL_TRANSITIONS:
        import difflib
        near = difflib.get_close_matches(name, vfx.ALL_TRANSITIONS, n=3)
        hint = f" - did you mean {' or '.join(near)}?" if near else ""
        raise SystemExit(f"{where}: unknown transition {val!r}{hint} "
                         f"(valid: {', '.join(vfx.ALL_TRANSITIONS)})")
    return name


def still_kb_span(z1: float) -> float:
    """How far a photo's Ken Burns zooms, from the style's push-in end scale
    (vlog: 1.04 -> 0.172). The Studio's photo preview loops use the same rule."""
    return (z1 - 1.0) * 1.8 + 0.10


def parse_shots(path: Path, text: str | None = None) -> list[ShotSpec]:
    """Read a shot list: one shot per line, `file  in  duration  [key=value ...]`.

    Keys: speed, x (crop centre 0..1), zoom (on/off), ramp (smash|bounce|rush,
    optionally @seconds into the shot for the hit), trans (transition into
    the shot), base (on/off: automatic exposure correction), exposure (stops)
    and warmth (log2 red/blue) nudges, kb (a photo's Ken Burns move: in, out,
    left, right), turn (90|180|270 clockwise) and flip (h). Blank lines and anything after # are ignored. A file name with
    spaces or # in it goes in double quotes: "My Clip (1).MOV"  0.5  2.0

    text: the list itself, when it is not in a file yet (the Studio's build
    pre-check); path then only names it in messages and places relative LUTs.
    """
    specs: list[ShotSpec] = []
    if text is None:
        text = Path(path).read_text(encoding="utf-8-sig")
    for n, raw in enumerate(text.lstrip("\ufeff").splitlines(), 1):
        line = raw.strip()
        if line.startswith('"'):
            end = line.find('"', 1)
            if end < 2 or (line[end + 1:] and not line[end + 1].isspace()):
                raise SystemExit(f"{path}:{n}: bad quoted file name in {line!r}")
            parts = [line[1:end]] + line[end + 1:].split("#", 1)[0].split()
        else:
            text = line.split("#", 1)[0].strip()
            if not text:
                continue
            parts = text.split()
        if len(parts) < 3:
            raise SystemExit(f"{path}:{n}: need `file in duration`, got {raw.strip()!r} "
                             '(a file name with spaces or # goes in double quotes)')
        gap = not line.startswith('"') and parts[0].lower() == GAP_NAME
        def warn(msg: str) -> None:
            print(f"warning: {path}:{n}: {msg}", file=sys.stderr)

        def num(text: str) -> float:
            v = float(text)
            if not math.isfinite(v):
                raise ValueError(text)
            return v

        def clamped(key: str, v: float, lo: float, hi: float) -> float:
            if not lo <= v <= hi:
                warn(f"{key}={v:g} is outside {lo:g}..{hi:g}; using {min(hi, max(lo, v)):g}")
            return min(hi, max(lo, v))

        def onoff(key: str, val: str) -> bool:
            v = val.lower()
            if v in ("on", "1", "yes", "true"):
                return True
            if v in ("off", "0", "no", "false"):
                return False
            raise SystemExit(f"{path}:{n}: {key} must be on or off, got {val!r}")

        try:
            spec = ShotSpec(parts[0], num(parts[1]), num(parts[2]), line=n, gap=gap)
        except ValueError:
            raise SystemExit(f"{path}:{n}: in and duration must be numbers: {raw.strip()!r} "
                             '(a file name with spaces or # goes in double quotes)')
        if gap:
            # an empty slot has no clip: only its length and the transition into it mean anything
            for kv in parts[3:]:
                key, eq, val = kv.partition("=")
                if key.lower() not in ("trans", "transition") or not eq or not val:
                    raise SystemExit(f"{path}:{n}: {GAP_NAME} (an empty slot, black) takes only trans=, "
                                     f"got {kv!r}")
                spec.transition = _transition_name(val, f"{path}:{n}", warn)
                spec.trans_set = True
            if spec.duration <= 0:
                raise SystemExit(f"{path}:{n}: duration must be > 0")
            if spec.src_in:
                warn(f"{GAP_NAME} has no clip; its in-point ({spec.src_in:g}) is ignored")
            spec.src_in = 0.0
            specs.append(spec)
            continue
        seen: set[str] = set()
        speed_set = False
        for kv in parts[3:]:
            key, eq, val = kv.partition("=")
            key = key.lower()
            if not eq or not val:
                raise SystemExit(f"{path}:{n}: {kv!r} needs a value: write {key}=...")
            if key == "transition":
                key = "trans"
            if key in seen:
                warn(f"{key} is given twice; the last one ({kv}) is used")
            seen.add(key)
            try:
                if key == "speed":
                    spec.speed = num(val)
                    speed_set = True
                elif key == "x":
                    spec.x = clamped("x", num(val), 0.0, 1.0)
                elif key == "fx":
                    spec.fx = onoff("fx", val)
                elif key == "grade":
                    if val.lower() not in ("auto", "off", "custom"):
                        raise SystemExit(f"{path}:{n}: grade must be auto, off or custom, got {val!r}")
                    spec.grade = val.lower()
                elif key in GRADE_KEYS:
                    name, lo, hi = GRADE_KEYS[key]
                    v = num(val)
                    if not lo <= v <= hi:
                        # ffmpeg's own limits: past them the render fails
                        raise SystemExit(f"{path}:{n}: {key}={v:g} is out of range ({lo:g} to {hi:g})")
                    spec.gcustom[name] = v
                elif key == "blur":
                    if val.lower() not in ("auto", "light", "off", "default"):
                        raise SystemExit(f"{path}:{n}: blur must be default, auto, light or off, got {val!r}")
                    spec.blur = val.lower()
                elif key == "y":
                    spec.y = clamped("y", num(val), 0.0, 1.0)
                elif key == "scale":
                    spec.scale = clamped("scale", num(val), 1.0, 4.0)
                elif key == "zoom":
                    spec.zoom = onoff("zoom", val)
                elif key == "reverse":
                    spec.reverse = onoff("reverse", val)
                elif key == "lut":
                    if val.lower() in ("on", "off", "1", "0", "yes", "no", "true", "false"):
                        spec.lut = onoff("lut", val)
                    else:
                        name, _, st = val.partition("@")
                        spec.lut_path = resolve_lut(name, f"{path}:{n}", Path(path).parent)
                        spec.lut_strength = clamped("lut strength", num(st), 0.0, 1.0) if st else 1.0
                elif key == "base":
                    spec.base = onoff("base", val)
                elif key == "exposure":
                    spec.exposure = clamped("exposure", num(val), -2.0, 2.0)
                elif key == "warmth":
                    spec.warmth = clamped("warmth", num(val), -1.0, 1.0)
                elif key == "ramp":
                    from .motion import parse_ramp
                    spec.ramp = parse_ramp(val)
                    if spec.ramp.hit is not None and not math.isfinite(spec.ramp.hit):
                        raise ValueError(val)
                elif key == "trans":
                    spec.transition = _transition_name(val, f"{path}:{n}", warn)
                    spec.trans_set = True
                elif key == "kb":
                    if val.lower() not in KB_MOVES:
                        raise SystemExit(f"{path}:{n}: kb must be {', '.join(KB_MOVES)}, got {val!r}")
                    spec.kb = val.lower()
                elif key == "turn":
                    if val not in TURNS:
                        raise SystemExit(f"{path}:{n}: turn must be 0, 90, 180 or 270 "
                                         f"(clockwise degrees), got {val!r}")
                    spec.turn = int(val)
                elif key == "flip":
                    if val.lower() not in ("h", "off", "none"):
                        raise SystemExit(f"{path}:{n}: flip must be h (mirror left-right) or off, got {val!r}")
                    spec.flip = val.lower() == "h"
                else:
                    raise SystemExit(f"{path}:{n}: unknown key {key!r} "
                                     "(speed, x, y, scale, zoom, trans, ramp, fx, grade, gsat, gcon, gwarm, gbri, blur, reverse, lut, "
                                     "base, exposure, warmth, kb, turn, flip)")
            except ValueError:
                raise SystemExit(f"{path}:{n}: bad value in {kv!r}")
        if spec.duration <= 0 or spec.speed <= 0 or spec.src_in < 0:
            raise SystemExit(f"{path}:{n}: in must be >= 0, duration and speed > 0")
        if spec.gcustom and spec.grade != "custom":
            keys = [k for k in GRADE_KEYS if GRADE_KEYS[k][0] in spec.gcustom]
            warn(f"{', '.join(keys)} only appl{'ies' if len(keys) == 1 else 'y'} "
                 "with grade=custom; ignored")
        if spec.ramp is not None:
            if speed_set and abs(spec.speed - 1.0) > 0.005:
                warn(f"speed={spec.speed:g} is ignored: the ramp sets this shot's speed")
            h = spec.ramp.hit
            if h is not None and not 0.0 <= h <= spec.duration:
                spec.ramp.hit = min(max(h, 0.0), spec.duration)
                warn(f"ramp hit @{h:g}s is outside the {spec.duration:g}s shot; "
                     f"using @{spec.ramp.hit:g}s")
        specs.append(spec)
    if not specs:
        raise SystemExit(f"{path}: no shots")
    return specs


def gap_segment(duration: float, transition: str = "cut", *, is_hook: bool = False) -> Segment:
    """An empty slot: no clip, black for `duration` (render.py draws it; nothing reads a file).

    It is a still (is_still) for everything that asks how much footage a shot can lend:
    a blend into or out of black has all the overlap it wants (edit._blend), as a photo has.
    No look applies to it (fx, film LUT, base correction off), and no zoom or pan."""
    return Segment(src=Path(GAP_NAME), src_in=0.0, src_out=duration, timeline_start=0.0,
                   duration=duration, speed=1.0, zoom_from=1.0, zoom_to=1.0, subject_x=0.5,
                   subject_y=0.5, transition=transition, shot_start=0.0, shot_end=0.0,
                   label=GAP_LABEL, is_hook=is_hook, is_still=True, gap=True, scene="black",
                   fx_enabled=False, lut_enabled=False, base_on=False)


def build_shot_plan(analyses: list[ClipAnalysis], specs: list[ShotSpec], style: Style,
                    *, grid: BeatGrid | None = None, xfade: bool = True) -> EditPlan:
    """An edit that plays exactly the listed shots, in order.

    The planner picks shots well but cannot be told "this splash, from 5.0 s,
    for two seconds, then the gate with the sign in frame". Everything after
    selection - crop, levelling, grade, Ken Burns on stills, transitions and
    render - is the same machinery the planner uses.
    """
    by_name: dict[str, list[ClipAnalysis]] = {}
    for a in analyses:
        for key in {a.label.lower(), a.path.name.lower()}:
            by_name.setdefault(key, []).append(a)

    segments: list[Segment] = []
    z0, z1 = style.zoom_range
    for idx, spec in enumerate(specs):
        if spec.gap:
            segments.append(gap_segment(spec.duration, "cut" if idx == 0 else spec.transition,
                                        is_hook=(idx == 0)))
            segments[-1].trans_locked = spec.trans_set
            continue
        hits = by_name.get(Path(spec.name).name.lower(), [])
        if len(hits) != 1:
            why = "matches none" if not hits else "matches several"
            raise SystemExit(f"shot {idx + 1} (line {spec.line}): {spec.name!r} {why} "
                             f"of the {len(analyses)} input files")
        clip = hits[0]
        if (spec.turn, spec.flip) != (getattr(clip, "turn", 0), getattr(clip, "flip", False)):
            # The analysis has to be of the turned picture (cli analyses each
            # file in the orientation its shots ask for): crop, subject, faces
            # and horizon are all measured on it.
            raise SystemExit(f"shot {idx + 1} (line {spec.line}): {spec.name} asks for "
                             f"turn={spec.turn} flip={'h' if spec.flip else 'off'}, but the clip "
                             f"was analysed at turn={getattr(clip, 'turn', 0)} "
                             f"flip={'h' if getattr(clip, 'flip', False) else 'off'}")
        if clip.is_still:
            # A photo is one frame for as long as it is held: in= and speed= do
            # nothing, and its nominal 10 s length is no limit.
            if spec.src_in or abs(spec.speed - 1.0) > 0.005:
                print(f"warning: shot {idx + 1} (line {spec.line}): {spec.name} is a photo; "
                      "its in and speed are ignored", file=sys.stderr)
            spec = replace(spec, src_in=0.0, speed=1.0)
        elif spec.kb is not None:
            print(f"warning: shot {idx + 1} (line {spec.line}): {spec.name} is a video; "
                  "kb= only moves photos", file=sys.stderr)
        need = spec.duration * spec.speed
        end = spec.src_in + need
        # A ramped shot's source span depends on where its hit lands, which needs
        # the music offset; motion.resolve_ramps checks it once that is known.
        if spec.ramp is None and not clip.is_still and end > clip.info.duration + 0.05:
            raise SystemExit(f"shot {idx + 1} (line {spec.line}): {spec.name} is "
                             f"{clip.info.duration:.2f}s long; {spec.src_in:.2f}+{need:.2f}s "
                             "runs past its end")
        if not clip.is_still:
            end = min(end, clip.info.duration)
        sx, sy = clip.subject_at(spec.src_in, min(end, clip.info.duration))
        if spec.x is not None:
            sx = spec.x
        cand = Candidate(clip, spec.src_in, end, 0.0, 0.0, 0.0, sx, sy,
                         0.0, clip.info.duration)
        pan = (0.0, 0.0)
        if not spec.zoom:
            zf = zt = 1.0
        elif clip.is_still:
            span = still_kb_span(z1)
            zf, zt = 1.0, 1.0 + span
            if spec.kb == "out":
                zf, zt = zt, zf
            elif spec.kb in ("left", "right"):
                zf = zt                     # a pan needs headroom all the way
                pan = (KB_PAN, -KB_PAN) if spec.kb == "left" else (-KB_PAN, KB_PAN)
            elif spec.kb is None:
                drift = 0.55 if idx % 2 == 0 else -0.55
                pan = (-drift * 0.5, drift * 0.5)
        elif style.zoom_mode == "none":
            zf = zt = 1.0
        elif style.zoom_mode == "out":
            zf, zt = z1, z0
        elif style.zoom_mode == "in":
            zf, zt = z0, z1
        else:
            zf, zt = (z0, z1) if idx % 2 == 0 else (z1, z0)
        segments.append(_make_segment(
            cand, spec.src_in, end, timeline_start=0.0, speed=spec.speed,
            zoom=(zf, zt), transition="cut" if idx == 0 else spec.transition,
            shake=0.0, style=style, is_hook=(idx == 0), pan=pan,
        ))
        segments[-1].trans_locked = spec.trans_set
        segments[-1].frame_x = spec.x
        # The duration asked for is the duration played, not src span / speed
        # rounded through a float trip.
        segments[-1].duration = spec.duration
        if spec.scale is not None or spec.y is not None:
            segments[-1].frame_zoom = spec.scale or 1.0
            segments[-1].frame_y = spec.y
        segments[-1].fx_enabled = spec.fx
        segments[-1].grade_mode = spec.grade
        segments[-1].grade_custom = dict(spec.gcustom) if spec.grade == "custom" else None
        segments[-1].blur_mode = spec.blur
        segments[-1].reverse = spec.reverse and spec.ramp is None and not segments[-1].is_still
        segments[-1].lut_enabled = spec.lut
        segments[-1].lut_path = spec.lut_path
        segments[-1].lut_strength = spec.lut_strength
        segments[-1].base_on = spec.base
        segments[-1].exposure_nudge = spec.exposure
        segments[-1].warmth_nudge = spec.warmth
        if spec.reverse and spec.ramp is not None:
            print(f"  warning: shot {idx + 1}: reverse is not supported on a ramped shot; it plays forwards",
                  file=sys.stderr)
        if spec.ramp is not None:
            from dataclasses import replace as _copy
            segments[-1].ramp = _copy(spec.ramp)

    # Blends asked for by name in the list. They are honoured even when automatic
    # transitions are off; one that has no spare source either side becomes a cut.
    from . import vfx
    for i in range(1, len(segments)):
        seg = segments[i]
        if vfx.is_xfade(seg.transition) and seg.trans_dur <= 0.01:
            name = seg.transition
            seg.transition = "cut"
            if not _blend(segments[i - 1], seg, name, style.xfade_dur or 0.25):
                print(f"  shot {i + 1}: no spare footage either side for trans={name}; using a cut")
    _assign_transitions(segments, style, enabled=xfade)
    t = 0.0
    for seg in segments:
        seg.timeline_start = t
        t += seg.duration
    places: list[str] = []
    for seg in segments:
        if seg.place and (not places or places[-1] != seg.place):
            places.append(seg.place)
    return EditPlan(segments=segments, duration=t, grid=grid, style=style, places=places)


@dataclass
class RampShortfall:
    """A hand ramp in a shot list that motion.resolve_ramps would refuse (see ramp_shortfalls)."""
    index: int                   # 0-based shot number
    spec: ShotSpec
    need: float                  # source seconds the ramp plays
    blend: float                 # source seconds the blend out of the shot plays on after it
    room: float                  # source seconds from the in-point to the clip's end
    clip_dur: float
    shift: float | None          # how much earlier the shot must start to fit (rounded up to 0.01 s);
                                 # None: not even from 0
    latest_in: float | None = None   # the latest in-point (shot lists have 3 decimals) at which it fits
    hit: float | None = None     # the hit it was checked at: the shot list's, or for a ramp without one,
                                 # the hit the engine could pick that needs the most (see ramp_shortfalls)


def ramp_shortfalls(specs: list[ShotSpec], clips: dict[str, tuple[float, bool]],
                    style: Style) -> list[RampShortfall]:
    """The ramped shots of a shot list that do not fit their clips, without analysing anything.

    clips: lowercase file name -> (duration, is a photo), as probed (`ffutil.probe`). A shot
    whose clip is not in it is skipped. This is the engine's own test, run early: the segments
    get the timing fields build_shot_plan gives them (a shot list's segment ends at the file's
    end, not at a detected camera cut), the named blends go through the same _blend, and the
    fit is motion.ramp_fit. A blend out of a ramped shot is sized before the ramp is (its
    room is measured from in + duration * speed), and the ramp must then leave room for it.

    A ramp with no hit (`ramp=bounce`) has it put on a beat by the engine (motion.resolve_ramps
    pick_hit: the strongest beat in 25-75% of the shot, else 45%), which is chosen for the music,
    not for the fit, and a smash's span moves a lot with its hit (2 s shot: 1.45 s of source at
    25%, 3.25 s at 75%). The beat is not known without the music analysis, so such a ramp must fit
    at every hit the engine could pick: it is checked at the one that needs the most (`hit`).
    """
    from copy import copy
    from . import motion, vfx

    def clip_of(spec: ShotSpec):
        # an empty slot (black) lends a blend all it needs, like a photo
        return (0.0, True) if spec.gap else clips.get(Path(spec.name).name.lower())

    def stub(k: int, spec: ShotSpec, src_in: float | None = None) -> Segment | None:
        c = clip_of(spec)
        if c is None:
            return None
        dur, still = c
        a = 0.0 if still else (spec.src_in if src_in is None else src_in)
        speed = 1.0 if still else spec.speed
        end = a + spec.duration * speed
        if not still:
            end = min(end, dur)
        seg = Segment(src=Path(spec.name), src_in=a, src_out=end, timeline_start=0.0,
                      duration=spec.duration, speed=speed, zoom_from=1.0, zoom_to=1.0,
                      subject_x=0.5, subject_y=0.5, transition="cut" if k == 0 else spec.transition,
                      shot_start=0.0, shot_end=dur, src_duration=dur, is_still=still)
        seg.reverse = spec.reverse and spec.ramp is None and not still
        seg.ramp = copy(spec.ramp) if spec.ramp is not None else None
        return seg

    def room_at(k: int, src_in: float, ramp) -> tuple[float, float, float]:
        """(need, room after the blend, blend) for shot k starting at src_in."""
        seg = stub(k, specs[k], src_in)
        seg.ramp = ramp
        nxt = stub(k + 1, specs[k + 1]) if k + 1 < len(specs) else None
        if nxt is not None and vfx.is_xfade(nxt.transition):
            _blend(seg, nxt, nxt.transition, style.xfade_dur or 0.25)
        need, avail = motion.ramp_fit(seg, ramp)
        return need, avail, seg.tail_out * motion.keyframes(ramp, seg.duration)[-1][1]

    def worst_hit(k: int, spec: ShotSpec) -> float:
        """The hit pick_hit could choose (25-75% of the shot, or 45%) at which the ramp lacks the most."""
        d = spec.duration
        cands = [d * 0.45] + [d * (0.25 + 0.01 * j) for j in range(51)]

        def short(h: float) -> float:
            ramp = copy(spec.ramp)
            ramp.hit = h
            need, avail, _ = room_at(k, spec.src_in, ramp)
            return need - avail
        return max(cands, key=short)

    out: list[RampShortfall] = []
    for k, spec in enumerate(specs):
        c = clip_of(spec)
        if spec.ramp is None or c is None or c[1]:
            continue
        ramp = copy(spec.ramp)
        if ramp.hit is None:
            ramp.hit = worst_hit(k, spec)
        need, avail, blend = room_at(k, spec.src_in, ramp)
        if need <= avail + motion.FIT_TOL:
            continue

        def fits(a: float) -> bool:
            n, v, _b = room_at(k, a, ramp)
            return n <= v + motion.FIT_TOL
        shift = latest = None
        if fits(0.0):
            # the room only grows as the in-point moves earlier: the latest in-point that fits, on
            # the shot list's 1 ms grid (what the engine will read), by bisection
            lo, hi = 0, int(math.floor(spec.src_in * 1000 + 1e-6))      # fits at lo / not at hi
            if fits(hi / 1000):
                lo = hi
            while hi - lo > 1:
                mid = (lo + hi) // 2
                lo, hi = (mid, hi) if fits(mid / 1000) else (lo, mid)
            latest = lo / 1000
            shift = min(spec.src_in, math.ceil(round((spec.src_in - latest) * 1000) / 10) / 100)
        out.append(RampShortfall(k, spec, need, blend, avail + blend, c[0], shift, latest, ramp.hit))
    return out

