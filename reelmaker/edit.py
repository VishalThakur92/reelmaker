"""The edit decision engine: pick shots, order them, and set per-shot treatment."""
from __future__ import annotations

import random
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
            kind = "photo" if s.is_still else "video"
            place = f" [{s.place}]" if s.place else ""
            mark = "*" if s.new_place else " "
            lines.append(
                f" {mark}{i:2d}. {s.timeline_start:6.2f}s +{s.duration:4.2f}s  "
                f"{(s.label or s.src.name)[:20]:20s} @{s.src_in:5.2f}s {kind} {s.transition:10s}"
                f"{('%.2f' % s.trans_dur) if s.trans_dur else '    ':>5s}"
                f" z{s.zoom_from:.2f}>{s.zoom_to:.2f} {s.scene:9s}{sp}{place}{tag}"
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
                _moment(c.clip, c.window(need_src)[0]) < _moment_back(after, 0.25):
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
        if seg.transition != "cut":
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
    half = min(half, tail_room - prev.tail_out, lead_room - seg.lead_in)
    if half < 0.08:
        return False
    seg.transition = name
    seg.trans_dur = half * 2
    prev.tail_out += half
    seg.lead_in += half
    return True


def build_plan(analyses: list[ClipAnalysis], grid: BeatGrid | None, style: Style,
               *, duration: float, seed: int = 0, hook_clip: Path | None = None,
               order: str = "score", xfade: bool = True,
               hook_at: float | None = None) -> EditPlan:
    rng = random.Random(seed)

    if grid is None or grid.beats.size < 4:
        empty = np.zeros(0)
        grid_for_cuts = BeatGrid(110.0, empty, empty, empty, empty, empty, duration)
    else:
        grid_for_cuts = grid
    slots = cut_plan(grid_for_cuts, duration, beats_per_cut=style.beats_per_cut)
    if not slots:
        raise SystemExit("Could not build a cut plan - check the music track and duration.")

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
        shift = min(style.hold_first, slots[1][1] - slots[1][0] - 0.25)
        if shift > 0:
            slots[0] = (s0, e0 + shift)
            slots[1] = (slots[1][0] + shift, slots[1][1])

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
                        key=lambda i: (grid.strength_at(slots[i][0]) if grid else 0.0, i),
                        reverse=True)
        slow_slots = set(ranked[: style.slowmo_count])

    # Spare source each shot should ideally keep for a blended transition.
    trans_margin = (style.xfade_dur / 2 if (xfade and style.xfade_pool
                                            and style.xfade_every > 0) else 0.0)

    time_cursor: dict[int, tuple[float, str, float]] = {}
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
            # Within one clip, keep moving forward through it.
            cursor = time_cursor.get(id(scoped))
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
            chosen = _pick(scoped, need_src, used, last_src, taken, clip_budget,
                           margin=trans_margin, after=cursor)
            if chosen is None and cursor is not None:
                chosen = _pick(scoped, need_src, used, last_src, taken,
                               clip_budget, margin=trans_margin)
        if chosen is None and scoped:
            # Nothing long enough here: take a shorter piece of this place rather
            # than jumping to another one and breaking the journey.
            for shrink in (0.75, 0.5, 0.35):
                chosen = _pick(scoped, max(MIN_SLOT, need_src * shrink), used,
                               last_src, taken, clip_budget)
                if chosen is not None:
                    src_try = chosen.window(max(MIN_SLOT, need_src * shrink))
                    need_src = src_try[1] - src_try[0]
                    break
        if chosen is None and forward:
            for nxt in forward[1:]:
                chosen = _pick(nxt, need_src, used, last_src, taken, clip_budget)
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
        elif grid is not None and grid.is_downbeat(slot_start) and style.transition != "cut":
            trans = "flash"
        if new_place:
            trans = "whip"        # the location change is the thing to signpost

        shake = 0.0
        if style.shake and grid is not None and grid.strength_at(slot_start) > 0.55:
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
            time_cursor[id(slot_scope[idx])] = _moment(chosen.clip, src_out)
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
        if chosen is None:
            break
        src_in, src_out = chosen.window(need)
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

    The appended shot is exactly as long as the transition that consumes it, so
    it adds nothing to the running time - the reel simply ends where it began.
    """
    if not plan.segments or plan.duration <= dur * 2:
        return
    first = plan.segments[0]
    span = dur * first.speed
    if not first.is_still and (first.src_in + span) > min(first.shot_end or 1e9,
                                                          first.src_duration or 1e9):
        span = max(0.0, min(first.shot_end or 1e9, first.src_duration or 1e9) - first.src_in)
        dur = span / max(first.speed, 1e-6)
    if dur < 0.2:
        return
    tail = replace(
        first,
        src_in=first.src_in, src_out=first.src_in + span,
        timeline_start=plan.duration, duration=dur,
        lead_in=0.0, tail_out=0.0,
        transition="fade", trans_dur=dur,     # a crossfade; xfade's dissolve dithers
        is_hook=False, new_place=False, shake=0.0, ramp=None,
    )
    plan.segments.append(tail)


# ---- hand-written shot lists ------------------------------------------------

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
    ramp: object = None          # motion.Ramp
    fx: bool = True              # fx=off: no filters on this clip
    grade: str = "auto"          # grade=auto|off|custom
    gcustom: dict = field(default_factory=dict)   # gsat= gcon= gwarm= gbri=
    blur: str = "default"        # blur=auto|light|off
    line: int = 0


def parse_shots(path: Path) -> list[ShotSpec]:
    """Read a shot list: one shot per line, `file  in  duration  [key=value ...]`.

    Keys: speed, x (crop centre 0..1), zoom (on/off), ramp (smash|bounce|rush,
    optionally @seconds into the shot for the hit), trans (transition into
    the shot). Blank lines and anything after # are ignored. A file name with
    spaces or # in it goes in double quotes: "My Clip (1).MOV"  0.5  2.0
    """
    specs: list[ShotSpec] = []
    for n, raw in enumerate(Path(path).read_text(encoding="utf-8-sig").splitlines(), 1):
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
        try:
            spec = ShotSpec(parts[0], float(parts[1]), float(parts[2]), line=n)
        except ValueError:
            raise SystemExit(f"{path}:{n}: in and duration must be numbers: {raw.strip()!r} "
                             '(a file name with spaces or # goes in double quotes)')
        for kv in parts[3:]:
            key, _, val = kv.partition("=")
            key = key.lower()
            try:
                if key == "speed":
                    spec.speed = float(val)
                elif key == "x":
                    spec.x = min(1.0, max(0.0, float(val)))
                elif key == "fx":
                    spec.fx = val.lower() not in ("off", "0", "no", "false")
                elif key == "grade":
                    if val not in ("auto", "off", "custom"):
                        raise SystemExit(f"{path}:{n}: grade must be auto, off or custom")
                    spec.grade = val
                elif key in ("gsat", "gcon", "gwarm", "gbri"):
                    spec.gcustom[{"gsat": "saturation", "gcon": "contrast", "gwarm": "warmth",
                                  "gbri": "brightness"}[key]] = float(val)
                elif key == "blur":
                    if val not in ("auto", "light", "off", "default"):
                        raise SystemExit(f"{path}:{n}: blur must be auto, light or off")
                    spec.blur = val
                elif key == "y":
                    spec.y = min(1.0, max(0.0, float(val)))
                elif key == "scale":
                    spec.scale = min(4.0, max(1.0, float(val)))
                elif key == "zoom":
                    spec.zoom = val.lower() not in ("off", "0", "no", "false")
                elif key == "ramp":
                    from .motion import parse_ramp
                    spec.ramp = parse_ramp(val)
                elif key in ("trans", "transition"):
                    spec.transition = val
                else:
                    raise SystemExit(f"{path}:{n}: unknown key {key!r} "
                                     "(speed, x, y, scale, zoom, trans, ramp, fx, grade, gsat, gcon, gwarm, gbri, blur)")
            except ValueError:
                raise SystemExit(f"{path}:{n}: bad value in {kv!r}")
        if spec.duration <= 0 or spec.speed <= 0 or spec.src_in < 0:
            raise SystemExit(f"{path}:{n}: in must be >= 0, duration and speed > 0")
        specs.append(spec)
    if not specs:
        raise SystemExit(f"{path}: no shots")
    return specs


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
        hits = by_name.get(Path(spec.name).name.lower(), [])
        if len(hits) != 1:
            why = "matches none" if not hits else "matches several"
            raise SystemExit(f"shot {idx + 1} (line {spec.line}): {spec.name!r} {why} "
                             f"of the {len(analyses)} input files")
        clip = hits[0]
        need = spec.duration * spec.speed
        end = spec.src_in + need
        # A ramped shot's source span depends on where its hit lands, which needs
        # the music offset; motion.resolve_ramps checks it once that is known.
        if spec.ramp is None and end > clip.info.duration + 0.05:
            raise SystemExit(f"shot {idx + 1} (line {spec.line}): {spec.name} is "
                             f"{clip.info.duration:.2f}s long; {spec.src_in:.2f}+{need:.2f}s "
                             "runs past its end")
        end = min(end, clip.info.duration)
        sx, sy = clip.subject_at(spec.src_in, end)
        if spec.x is not None:
            sx = spec.x
        cand = Candidate(clip, spec.src_in, end, 0.0, 0.0, 0.0, sx, sy,
                         0.0, clip.info.duration)
        pan = (0.0, 0.0)
        if not spec.zoom:
            zf = zt = 1.0
        elif clip.is_still:
            span = (z1 - 1.0) * 1.8 + 0.10
            zf, zt = 1.0, 1.0 + span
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

