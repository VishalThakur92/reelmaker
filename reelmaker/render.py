"""Build and run the ffmpeg filter graph for an EditPlan."""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import math
import os
import subprocess
import tempfile
import shutil
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import compose, motion, vfx
import numpy as np
from .edit import EditPlan, Segment
from .ffutil import FFMPEG, is_image, probe, probe_audio_duration, run
from .styles import Style

OUT_W, OUT_H = 1080, 1920        # full-quality Instagram reel frame
SUPERSAMPLE = 1.45               # extra pixels fed to zoompan so punch-ins stay sharp

# Gentle per-shot corrections for the light the shot was taken in. These sit under
# the style's own grade, which is applied once to the whole reel.
SCENE_GRADE: dict[str, dict[str, float]] = {
    "golden":   {"sat": 1.06, "con": 1.03, "warm": 0.055, "gamma": 1.02},
    "blue":     {"sat": 1.12, "con": 1.08, "warm": -0.045, "gamma": 1.04},
    "overcast": {"sat": 1.18, "con": 1.12, "warm": 0.030, "gamma": 1.00},
    "daylight": {"sat": 1.02, "con": 1.01, "warm": 0.000, "gamma": 1.00},
    "night":    {"sat": 1.06, "con": 1.06, "warm": -0.020, "gamma": 1.07},
}


@dataclass
class RenderOptions:
    """Render settings. `out_h` drives everything resolution-dependent: blur
    radii, shake amplitude and channel shifts are all scaled by out_h/1920 so a
    draft at half size looks like the final, only softer."""
    fps: int = 30
    crf: int = 19
    preset: str = "medium"
    music: Path | None = None
    music_start: float = 0.0
    music_gain_db: float = 0.0
    music_fade_out: float | None = None   # seconds; None = automatic, 0 = none
    music_delay: float = 0.0              # silence before the music enters
    keep_audio: bool = False
    source_gain_db: float = -1.0
    duck: bool = True
    ass_path: Path | None = None
    loudness: float | None = -14.0       # LUFS target; None = fixed gains + limiter
    audio_bitrate: str = "192k"
    threads: int = 0
    compose_mode: str = "thirds"
    comp_zoom: float = 1.25
    level: bool = True
    scene_grade: bool = True
    tonemap: str = "hable"
    # vfx
    # output geometry; a draft render lowers these and scales effects to match
    out_w: int = OUT_W
    out_h: int = OUT_H
    supersample: float = SUPERSAMPLE
    scale_flags: str = "lanczos"
    smooth_slowmo: bool = True
    motion_blur: bool = True
    film_look: float = 1.0        # scales the style's halation/bloom/grain/fringe
    lut: Path | None = None
    lut_strength: float = 1.0
    light_leaks: float = 0.0      # 0 = off
    leak_texture: Path | None = None
    sky: Path | None = None
    sky_masks: dict = field(default_factory=dict)   # segment index -> mask png
    punches: object = None        # motion.Punches: beat-reactive zooms and flashes
    # Render each shot on its own, several at once, and keep the results: a
    # shot that has not changed is reused on the next render. 0 workers = auto.
    look: dict | None = None      # Studio look overrides; see resolve_look
    # encoding: a target bitrate (Mbps, VBR) instead of constant quality, and the codec
    music_available: float | None = None   # seconds of music from music_start to the track's end
    ramp_audio: dict | None = None         # shot index -> kept sound resampled along its ramp
    video_mbps: float | None = None
    max_mbps: float | None = None # peak cap over any one second; default 1.15x the target
    two_pass: bool = False        # two-pass VBR: measured on the reel, the worst frames went
                                  # from VMAF 52 to 76 at the same 20 Mbps (x264, 2K60)
    codec: str = "h264"           # h264 | hevc
    parallel: bool = True
    workers: int = 0
    cache_dir: Path | None = None
    cache_gb: float = 8.0


def _even(x: float) -> int:
    return max(2, int(round(x / 2.0)) * 2)


def _look_scale(opts: RenderOptions) -> float:
    """How much to shrink pixel-measured effects for this output size."""
    return max(0.15, opts.out_h / OUT_H)


def _crop(seg: Segment, opts: RenderOptions) -> compose.CropWindow:
    if seg.frame_zoom > 0:
        return compose.manual_window(seg.width, seg.height, cx=seg.subject_x,
                                     cy=0.5 if seg.frame_y is None else seg.frame_y,
                                     zoom=seg.frame_zoom)
    return compose.crop_window(
        seg.width, seg.height,
        subject_x=seg.subject_x, subject_y=seg.subject_y,
        horizon_y=seg.horizon_y, horizon_conf=seg.horizon_conf, roll=seg.roll,
        face_conf=seg.face_conf, face_x=seg.face_x, face_y=seg.face_y,
        mode=opts.compose_mode,
        comp_zoom=opts.comp_zoom, level=opts.level,
    )


LOOK_KEYS = ("saturation", "warmth", "contrast", "brightness", "vignette", "sharpen", "glow", "grain")


def style_look(style: Style) -> dict:
    """The look a style applies by default, in the Studio's terms."""
    return {"saturation": style.saturation, "warmth": style.warmth, "contrast": 1.0, "brightness": 0.0,
            "vignette": style.vignette, "sharpen": style.sharpen, "glow": style.halation, "grain": style.grain}


def resolve_look(opts: RenderOptions, style: Style) -> dict:
    """Style defaults with the Studio's overrides applied. A filter switched off
    gets its neutral value; a missing key keeps the style's default, so a reel
    with no look renders exactly as before."""
    over = opts.look or {}
    base = style_look(style)
    neutral = {"saturation": 1.0, "warmth": 0.0, "contrast": 1.0, "brightness": 0.0,
               "vignette": 0.0, "sharpen": 0.0, "glow": 0.0, "grain": 0.0}
    out = {"enabled": over.get("enabled", True) is not False,
           "auto_grade": over.get("auto_grade", True) is not False,
           "motion_blur": over.get("motion_blur", "auto"),
           # bloom and fringe are style extras with no control of their own; they follow glow and grain
           "bloom_on": True, "fringe_on": True}
    for k in LOOK_KEYS:
        v = over.get(k)
        if isinstance(v, dict):
            out[k] = float(v.get("value", base[k])) if v.get("on", True) else neutral[k]
            if k == "glow": out["bloom_on"] = bool(v.get("on", True))
            if k == "grain": out["fringe_on"] = bool(v.get("on", True))
        else:
            out[k] = base[k]
    return out


def _clip_on(seg: Segment, L: dict) -> bool:
    return L["enabled"] and seg.fx_enabled


def _blur_frames(seg: Segment, L: dict, opts: RenderOptions) -> int | None:
    """How many frames motion blur blends on this clip: 0 = none, None = automatic."""
    # Motion blur is its own setting: switching a clip's filters off does not
    # remove it. It never applies to ramps (vfx.retime handles constant speed).
    if not opts.motion_blur or seg.ramp is not None:
        return 0
    mode = seg.blur_mode if seg.blur_mode != "default" else L["motion_blur"]
    return {"off": 0, "light": 2}.get(mode)


def _look_filters(idx: int, seg: Segment, opts: RenderOptions, style: Style, L: dict, damp: float) -> list[str]:
    """The reel-wide look, applied to one clip. Per clip rather than after the
    join, so a clip can opt out, and because one setting cannot serve a dark and
    a bright shot alike (tonal effects scale per segment)."""
    if not _clip_on(seg, L):
        return []
    f: list[str] = []
    if abs(L["saturation"] - 1.0) > 0.01:
        f.append(f"eq=saturation={L['saturation']:.3f}")
    if abs(L["warmth"]) > 0.005:
        w = L["warmth"]
        f.append(f"colorbalance=rh={w:.3f}:bh={-w:.3f}:rs={w * 0.5:.3f}:bs={-w * 0.5:.3f}")
    if abs(L["contrast"] - 1.0) > 0.005 or abs(L["brightness"]) > 0.005:
        f.append(f"eq=contrast={L['contrast']:.3f}:brightness={L['brightness']:.3f}")
    if L["vignette"] > 0.01:
        f.append(f"vignette=angle={math.pi / 5 * min(1.0, L['vignette']):.4f}:mode=forward")
    if L["sharpen"] > 0.01:
        f.append(f"unsharp=5:5:{L['sharpen']:.2f}:5:5:0.0")
    look = max(0.0, opts.film_look)
    px = _look_scale(opts)
    glow = vfx.halation(L["glow"] * look * damp, scale=px)
    if L["bloom_on"]:
        glow += vfx.bloom(style.bloom * look * damp, scale=px)
    # the glow filters branch with named links; name them per clip
    f += [g.replace("[hl_a]", f"[hl{idx}a]").replace("[hl_b]", f"[hl{idx}b]")
           .replace("[hl_blur]", f"[hl{idx}blur]") for g in glow]
    if L["fringe_on"]:
        f += vfx.chroma_fringe(style.fringe * look, scale=px)
    grain = vfx.grain(L["grain"] * look)
    if not f and not grain and opts.lut is None:
        # every look filter is off: leave the picture alone (no hidden
        # roll-off, no RGB round trip)
        return []
    f += vfx.highlight_rolloff(0.25 * look)
    if opts.lut is not None:
        f += vfx.lut_filters(Path(opts.lut), opts.lut_strength)
    f.append("format=yuv420p")
    f += grain
    return f


def _scene_filters(seg: Segment, opts: RenderOptions,
                   style: Style | None = None) -> list[str]:
    """Per-shot grading.

    Contrast and the highlight shoulder live here rather than after the concat,
    because one setting cannot serve a dark forest and a bright overcast summit
    in the same reel - the average just splits the difference and clips the
    brighter shot. Each frame passes through either way, so this costs nothing.
    """
    out: list[str] = []
    L = resolve_look(opts, style) if style is not None else {"enabled": True, "auto_grade": True}
    if not (L["enabled"] and seg.fx_enabled) or seg.grade_mode == "off":
        return out
    if seg.grade_mode == "custom":
        c = seg.grade_custom or {}
        sat, con, bri = c.get("saturation", 1.0), c.get("contrast", 1.0), c.get("brightness", 0.0)
        if abs(sat - 1) > 0.005 or abs(con - 1) > 0.005 or abs(bri) > 0.005:
            out.append(f"eq=saturation={sat:.3f}:contrast={con:.3f}:brightness={bri:.3f}")
        w = c.get("warmth", 0.0)
        if abs(w) > 0.005:
            out.append(f"colorbalance=rh={w:.3f}:bh={-w:.3f}:rm={w * 0.6:.3f}:bm={-w * 0.6:.3f}")
        return out
    if not L["auto_grade"]:
        return out
    if style is not None:
        contrast = 1.0 + (style.contrast - 1.0) * vfx.contrast_damping(seg.highlight_share)
        if abs(contrast - 1.0) > 0.005:
            out.append(f"eq=contrast={contrast:.3f}")
        out += vfx.highlight_rolloff(vfx.rolloff_amount(seg.highlight_share))
    if not opts.scene_grade:
        return out
    g = SCENE_GRADE.get(seg.scene)
    if not g:
        return out
    if abs(g["sat"] - 1) > 0.005 or abs(g["con"] - 1) > 0.005 or abs(g["gamma"] - 1) > 0.005:
        out.append(f"eq=saturation={g['sat']:.3f}:contrast={g['con']:.3f}:gamma={g['gamma']:.3f}")
    if abs(g["warm"]) > 0.005:
        w = g["warm"]
        out.append(f"colorbalance=rh={w:.3f}:bh={-w:.3f}:rm={w * 0.6:.3f}:bm={-w * 0.6:.3f}")
    return out


SEEK_PAD = 1.0   # open each clip this far before the shot needs it
# Source read past a shot's end. minterpolate stops at the last input frame's
# timestamp and atempo drops its last ~1024 samples on flush, so a shot cut
# exactly at src_out came out short (0.25x: 5 frames; every cut ~21 ms of
# audio) and everything after it moved early. The extra is trimmed away.
RETIME_PAD = 0.12


def frame_spans(segs, fps: int) -> list[tuple[int, int]]:
    """Each shot's first and end output frame on the reel, overlaps included.

    Boundaries are rounded on the reel's own clock, not shot by shot, so frame
    rounding never builds up across cuts (it drifted 2.5 frames by the 5th cut
    of 0.47 s shots at 30 fps, and 0.4 s over a reel at 25 fps)."""
    spans = []
    t = 0.0
    for s in segs:
        a = int(round((t - s.lead_in) * fps))
        b = int(round((t + s.duration + s.tail_out) * fps))
        spans.append((a, max(b, a + 1)))
        t += s.duration
    return spans


def frame_aligned(segs, fps: int) -> list:
    """Copies of the shots whose overlaps (lead-in, tail-out) are whole frames on
    the reel's clock, so where a shot reads its source agrees with where it sits
    (a quarter-frame fade overlap put blended shots a frame early)."""
    out = []
    t = 0.0
    for s, (a, b) in zip(segs, frame_spans(segs, fps)):
        lead = max(0.0, t - a / fps) if s.lead_in > 0 else 0.0
        tail = max(0.0, b / fps - (t + s.duration)) if s.tail_out > 0 else 0.0
        out.append(replace(s, lead_in=lead, tail_out=tail))
        t += s.duration
    return out


def _src_window(seg: Segment) -> tuple[float, float]:
    """The span of the source a shot's chain reads, including any overlap it
    lends to a neighbouring blend."""
    if seg.ramp is not None:
        kf = motion.keyframes(seg.ramp, seg.duration)
        lead = min(seg.lead_in, seg.src_in / kf[0][1])
        return (seg.src_in - lead * kf[0][1],
                min(seg.src_duration or 1e9, seg.src_out + seg.tail_out * kf[-1][1] + RETIME_PAD))
    return (max(0.0, seg.src_in - seg.lead_in * seg.speed),
            min(seg.src_duration or 1e9, seg.src_out + seg.tail_out * seg.speed + RETIME_PAD))


def _seek(seg: Segment) -> float:
    """Where to open a clip. Seeking on input skips decoding everything before
    the shot; frames come out identical (measured: SSIM 1.000 against decoding
    from the start), and a 28-shot reel rendered 33% faster."""
    if seg.is_still:
        return 0.0
    return max(0.0, _src_window(seg)[0] - SEEK_PAD)


def _video_chain(idx: int, seg: Segment, opts: RenderOptions, style: Style,
                 input_idx: int, extra: dict, seek: float = 0.0,
                 nframes_out: int | None = None) -> tuple[str, str, float]:
    """One shot's filter chain. Returns (chain, label, rendered length in seconds).

    The rendered length includes any overlap lent to neighbouring transitions,
    so it can exceed the shot's own timeline duration. `nframes_out` is the
    shot's exact frame count on the reel (see frame_spans); the chain always
    delivers exactly that many frames.
    """
    win = _crop(seg, opts)
    ss_w = _even(opts.out_w * opts.supersample)
    ss_h = _even(opts.out_h * opts.supersample)
    if nframes_out is None:
        nframes_out = max(1, int(round((seg.lead_in + seg.duration + seg.tail_out) * opts.fps)))
    length = nframes_out / opts.fps
    nframes = max(2, nframes_out)
    label = f"v{idx}"

    zf, zt = seg.zoom_from, seg.zoom_to
    if seg.shake > 0:
        zf, zt = max(zf, 1.03), max(zt, 1.03)
    zoom_expr = f"{zf:.4f}+({zt - zf:.4f})*min(on/{nframes - 1},1)"
    if opts.punches is not None and opts.punches.zooms:
        # Punch-ins ride on the shot's own supersampled zoom, so they stay sharp.
        # 'on' counts this shot's output frames; place them on the reel's clock.
        t0 = seg.timeline_start - seg.lead_in
        pulse = motion.pulse_sum(f"({t0:.4f}+on/{opts.fps})", opts.punches.zooms,
                                 tau=motion.PULSE_TAU, length=motion.PULSE_LEN,
                                 window=(t0, t0 + length))
        if pulse:
            zoom_expr = f"({zoom_expr})*(1+{pulse})"

    shake_px = seg.shake * opts.supersample * _look_scale(opts)
    sx = f"+{shake_px:.2f}*sin(on*1.9)" if shake_px else ""
    sy = f"+{shake_px:.2f}*cos(on*2.7)" if shake_px else ""
    if abs(seg.pan_to - seg.pan_from) > 1e-3 or abs(seg.pan_from) > 1e-3:
        pan = f"({seg.pan_from:.3f}+({seg.pan_to - seg.pan_from:.3f})*min(on/{nframes - 1},1))"
        x_expr = f"(iw/2-(iw/zoom/2))*(1+{pan}){sx}"
    else:
        x_expr = f"iw/2-(iw/zoom/2){sx}"
    y_expr = f"ih/2-(ih/zoom/2){sy}"

    parts: list[str] = []
    short_head = 0.0          # lead-in the source could not supply (start of the clip)
    if seg.is_still:
        pass
    elif seg.ramp is not None:
        kf = motion.keyframes(seg.ramp, seg.duration)
        lead = min(seg.lead_in, seg.src_in / kf[0][1])
        short_head = seg.lead_in - lead
        src_a, src_b = _src_window(seg)
        parts.append(f"trim=start={src_a - seek:.4f}:end={src_b - seek:.4f}")
        parts.append("setpts='" + motion.setpts_expr(kf, seg.duration, fps=opts.fps,
                                                     lead_in=lead) + "'")
    else:
        src_a, src_b = _src_window(seg)
        short_head = max(0.0, seg.lead_in - (seg.src_in - src_a) / max(seg.speed, 1e-6))
        parts.append(f"trim=start={src_a - seek:.4f}:end={src_b - seek:.4f}")
        parts.append(f"setpts=(PTS-STARTPTS)/{seg.speed:.6f}")

    if abs(win.roll) > 0.05:
        parts.append(f"rotate={math.radians(win.roll):.6f}:ow=iw:oh=ih:c=black")
    parts.append(f"crop={win.cw}:{win.ch}:{win.cx}:{win.cy}")

    # Tone map after the crop (a pure window, so nothing is resampled yet) and
    # before everything that grades or measures the picture.
    if seg.is_hdr and opts.tonemap != "none":
        parts += vfx.tonemap_filters(opts.tonemap)

    # Retime after cropping: optical flow on a smaller frame is far cheaper.
    if seg.ramp is not None:
        # Interpolate if any part is slow; frame blending would smear the slow
        # half, so the fast half goes without it.
        slowest = min(v for _, v in motion.keyframes(seg.ramp, seg.duration))
        parts += vfx.retime(slowest, opts.fps, smooth=opts.smooth_slowmo,
                            motion_blur=False)
    else:
        parts += vfx.retime(seg.speed if not seg.is_still else 1.0, opts.fps,
                            smooth=opts.smooth_slowmo, motion_blur=opts.motion_blur,
                            blur_frames=_blur_frames(seg, resolve_look(opts, style), opts))

    parts.append(f"scale={ss_w}:{ss_h}:flags={opts.scale_flags}")
    parts.append("setsar=1")
    parts.append(f"zoompan=z='{zoom_expr}':x='{x_expr}':y='{y_expr}'"
                 f":d=1:s={opts.out_w}x{opts.out_h}:fps={opts.fps}")
    if short_head * opts.fps >= 0.5:
        # Hold the first frame for lead-in the source does not have, so the shot
        # still starts where the blend expects it.
        parts.append(f"tpad=start_mode=clone:start_duration={short_head:.4f}")
    parts += _scene_filters(seg, opts, style)
    parts += _look_filters(idx, seg, opts, style, resolve_look(opts, style), extra.get("damp", 1.0))

    head = f"[{input_idx}:v]"
    chain = head + ",".join(parts)

    # Sky replacement needs its own inputs, so it is spliced in as its own step.
    sky = extra.get("sky_inputs", {}).get(idx)
    if sky is not None:
        sky_idx, mask_idx = sky
        chain += f"[s{idx}_base];"
        chain += (f"[{sky_idx}:v]scale={opts.out_w}:{opts.out_h}:"
                  f"force_original_aspect_ratio=increase,"
                  f"crop={opts.out_w}:{opts.out_h},setsar=1[s{idx}_sky];")
        chain += (f"[{mask_idx}:v]scale={opts.out_w}:{opts.out_h},format=gray[s{idx}_m];")
        chain += (f"[s{idx}_base][s{idx}_sky][s{idx}_m]maskedmerge[s{idx}_out];")
    else:
        chain += ","

    post: list[str] = []
    if not vfx.is_xfade(seg.transition):
        post += vfx.head_filters(seg.transition, fps=opts.fps,
                                 scale=_look_scale(opts))
    # Exactly the planned frames: hold the last frame if the source ran out
    # (end of the clip, or a retime that stopped short), then cut by frame count.
    post.append("tpad=stop_mode=clone:stop_duration=2")
    post.append(f"trim=end_frame={nframes_out}")
    post.append("setpts=PTS-STARTPTS")
    # xfade refuses to join links whose timebases differ, and concat emits its
    # own; pin every shot and every join to the output frame rate.
    post.append(f"settb=1/{opts.fps}")

    if sky is not None:
        chain += f"[s{idx}_out]" + ",".join(post) + f"[{label}]"
    else:
        chain += ",".join(post) + f"[{label}]"
    return chain, label, length


def _audio_chain(idx: int, seg: Segment, opts: RenderOptions,
                 silent_input: int | None, seek: float = 0.0) -> tuple[str, str]:
    label = f"a{idx}"
    if silent_input is not None:
        return (f"[{silent_input}:a]atrim=duration={seg.duration:.4f},"
                f"asetpts=N/SR/TB[{label}]"), label
    steps: list[str] = []
    tempo = seg.speed
    while tempo < 0.5 - 1e-6:
        steps.append("atempo=0.5")
        tempo /= 0.5
    if abs(tempo - 1.0) > 1e-4:          # atempo=1 still drops samples at the end
        steps.append(f"atempo={tempo:.6f}")
    # Hard-trimmed sound clicks at every cut where the waveform is not at zero.
    # A 15 ms ramp at each edge is inaudible as a fade and removes the click.
    edge = min(0.015, seg.duration / 4)
    # Read past the shot's end (atempo drops its last samples) and pad (the clip's
    # sound can end before its picture), so every shot's sound is exactly its
    # length. Short segments made all later sound early: 21 ms per cut, 40 ms per
    # half-speed shot, 0.25 s after a clip whose audio track was short.
    end = seg.src_out + RETIME_PAD * min(1.0, max(seg.speed, 0.1))
    chain = ",".join([
        f"[{idx}:a]atrim=start={seg.src_in - seek:.4f}:end={end - seek:.4f}",
        "asetpts=N/SR/TB", *steps, "aresample=48000", "apad",
        f"atrim=duration={seg.duration:.4f}", "asetpts=N/SR/TB",
        f"afade=t=in:d={edge:.4f}",
        f"afade=t=out:st={max(0.0, seg.duration - edge):.4f}:d={edge:.4f}",
    ]) + f"[{label}]"
    return chain, label


def ramp_audio(seg: Segment, path: Path, sr: int = 48000) -> bool:
    """Kept sound for a speed-ramped shot, resampled along the ramp's own speed
    curve, so it stays on the picture through the whole shot (pitch follows the
    speed, like tape). A single average tempo put it up to 0.4 s off inside the
    shot, and atempo cannot follow a curve: each tempo change drops ~20 ms."""
    kf = motion.keyframes(seg.ramp, seg.duration)
    t, x = motion.source_curve(kf, seg.duration)
    raw = subprocess.run([FFMPEG, "-v", "error", "-ss", f"{seg.src_in:.4f}", "-t", f"{float(x[-1]) + 0.2:.4f}",
                          "-i", str(seg.src), "-vn", "-ac", "2", "-ar", str(sr), "-f", "f32le", "-"],
                         capture_output=True).stdout
    a = np.frombuffer(raw, np.float32)
    if a.size < 4:
        return False
    a = a.reshape(-1, 2)
    n = int(round(seg.duration * sr))
    pos = np.interp(np.arange(n) / sr, t, x) * sr
    i0 = np.clip(pos.astype(np.int64), 0, len(a) - 1)
    i1 = np.clip(i0 + 1, 0, len(a) - 1)
    f = (pos - np.floor(pos))[:, None].astype(np.float32)
    y = a[i0] * (1 - f) + a[i1] * f
    y[pos >= len(a)] = 0.0                       # past the end of the clip's sound
    r = subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "f32le", "-ar", str(sr), "-ac", "2", "-i", "-",
                        "-c:a", "pcm_f32le", str(path)], input=y.astype(np.float32).tobytes(),
                       capture_output=True)
    return r.returncode == 0


def _grade(style: Style) -> list[str]:
    """Reel-wide look. Contrast is deliberately absent: it is applied per shot,
    scaled to that shot's own brightness."""
    f: list[str] = []
    if abs(style.saturation - 1.0) > 0.01:
        f.append(f"eq=saturation={style.saturation:.3f}")
    if abs(style.warmth) > 0.005:
        w = style.warmth
        f.append(f"colorbalance=rh={w:.3f}:bh={-w:.3f}:rs={w * 0.5:.3f}:bs={-w * 0.5:.3f}")
    if style.vignette > 0.01:
        f.append(f"vignette=angle={math.pi / 5 * style.vignette:.4f}:mode=forward")
    if style.sharpen > 0.01:
        f.append(f"unsharp=5:5:{style.sharpen:.2f}:5:5:0.0")
    return f


def _source_input(seg: Segment, opts: RenderOptions) -> list[str]:
    """ffmpeg input options for one shot's source, opened where the shot starts."""
    if seg.is_still:
        need = seg.lead_in + seg.duration + seg.tail_out + 0.5
        return ["-loop", "1", "-framerate", str(opts.fps), "-t", f"{need:.4f}", "-i", str(seg.src.resolve())]
    s = _seek(seg)
    a, b = _src_window(seg)
    return ["-ss", f"{s:.3f}", "-t", f"{b - s + SEEK_PAD:.3f}", "-i", str(seg.src.resolve())]


def build_graph(plan: EditPlan, opts: RenderOptions,
                prerendered: list[Path] | None = None) -> tuple[list[str], str, bool]:
    """The whole reel as one filter graph.

    With `prerendered`, each shot's video comes from a file already rendered by
    its own chain (see render_shot); the graph then only joins the shots and
    applies the reel-wide look, audio and captions."""
    segs = frame_aligned(plan.segments, opts.fps)
    inputs: list[str] = []
    seg_input: list[int] = []      # where each shot's source is (for its video, or its audio)
    pre_input: list[int] = []      # where each pre-rendered shot is
    if prerendered is not None:
        for f in prerendered:
            pre_input.append(len(pre_input))
            inputs += ["-i", str(Path(f).resolve())]
        nxt = len(prerendered)
        if opts.keep_audio:        # the clips' own sound still comes from the sources
            for seg in segs:
                seg_input.append(nxt); nxt += 1
                inputs += _source_input(seg, opts)
        else:
            seg_input = [-1] * len(segs)
    else:
        for seg in segs:
            seg_input.append(len(seg_input))
            inputs += _source_input(seg, opts)
        nxt = len(segs)

    music_idx: int | None = None
    if opts.music is not None:
        music_idx = nxt; nxt += 1
        inputs += ["-ss", f"{opts.music_start:.3f}", "-i", str(opts.music.resolve())]

    has_src_audio = [False if seg.is_still else probe(seg.src).has_audio for seg in segs]
    silent_idx: int | None = None
    if opts.keep_audio and not all(has_src_audio):
        silent_idx = nxt; nxt += 1
        inputs += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]

    leak_idx: int | None = None
    if opts.light_leaks > 0 and opts.leak_texture is not None:
        leak_idx = nxt; nxt += 1
        inputs += ["-loop", "1", "-framerate", str(opts.fps),
                   "-t", f"{plan.duration + 1:.3f}", "-i", str(opts.leak_texture.resolve())]

    sky_inputs: dict[int, tuple[int, int]] = {}
    if opts.sky is not None and opts.sky_masks:
        sky_idx = nxt; nxt += 1
        inputs += ["-loop", "1", "-framerate", str(opts.fps),
                   "-t", f"{plan.duration + 1:.3f}", "-i", str(Path(opts.sky).resolve())]
        for i, mask in sorted(opts.sky_masks.items()):
            m_idx = nxt; nxt += 1
            inputs += ["-loop", "1", "-framerate", str(opts.fps),
                       "-t", f"{plan.duration + 1:.3f}", "-i", str(Path(mask).resolve())]
            sky_inputs[i] = (sky_idx, m_idx)

    extra = {"sky_inputs": sky_inputs, "damp": reel_damp(plan)}
    spans = frame_spans(segs, opts.fps)
    chains: list[str] = []
    labels: list[str] = []
    for i, seg in enumerate(segs):
        nfr = spans[i][1] - spans[i][0]
        if prerendered is not None:
            label = f"v{i}"
            chain = (f"[{pre_input[i]}:v]settb=1/{opts.fps},setpts=PTS-STARTPTS,"
                     f"tpad=stop_mode=clone:stop_duration=2,trim=end_frame={nfr},"
                     f"setpts=PTS-STARTPTS,settb=1/{opts.fps}[{label}]")
        else:
            chain, label, _ = _video_chain(i, seg, opts, plan.style, seg_input[i], extra,
                                           seek=_seek(seg), nframes_out=nfr)
        chains.append(chain)
        labels.append(label)

    # Fold the shots together. A hard cut is a plain concat; a blended transition
    # overlaps the two shots, which is why each lent the other half its length.
    # Offsets and overlaps are whole frames, from the same boundaries as the shots,
    # so the joined reel is exactly as long as planned (xfades lost a frame each).
    acc = labels[0]
    acc_end = spans[0][1]
    for i in range(1, len(segs)):
        seg = segs[i]
        out = f"x{i}"
        a, b = spans[i]
        overlap = acc_end - a
        if vfx.is_xfade(seg.transition) and seg.trans_dur > 0.01 and overlap >= 1:
            chains.append(f"[{acc}][{labels[i]}]xfade="
                          f"transition={vfx.XFADE[seg.transition]}:"
                          f"duration={overlap / opts.fps:.6f}:offset={a / opts.fps:.6f},"
                          f"settb=1/{opts.fps}[{out}]")
            acc_end = b
        else:
            chains.append(f"[{acc}][{labels[i]}]concat=n=2:v=1:a=0,"
                          f"settb=1/{opts.fps}[{out}]")
            acc_end += b - a
        acc = out

    # ---- look ------------------------------------------------------------
    # The grade and look are applied per clip (see _look_filters). Only effects
    # that run on the reel's own clock stay here.
    post: list[str] = []
    if opts.punches is not None and opts.punches.flashes:
        flash = motion.pulse_sum("t", opts.punches.flashes, tau=motion.FLASH_TAU,
                                 length=motion.FLASH_LEN)
        post.append(f"eq=brightness='{flash}':eval=frame")

    body = f"[{acc}]" + ",".join(post) + "[vlook]" if post else f"[{acc}]null[vlook]"
    chains.append(body)
    cur = "vlook"

    if leak_idx is not None:
        chains.append(f"[{leak_idx}:v]" + vfx.LightLeak(opts.light_leaks)
                      .filters(opts.out_w, opts.out_h, plan.duration) + "[leak]")
        chains.append(f"[{cur}]format=gbrp[leak_base];"
                      f"[leak_base][leak]blend=all_mode=screen:"
                      f"all_opacity={min(1.0, opts.light_leaks):.3f}[leaked]")  # screen: opacity = strength
        cur = "leaked"

    tail: list[str] = []
    if opts.ass_path is not None:
        tail.append(f"subtitles={opts.ass_path.name}:fontsdir=.")
    tail.append("format=yuv420p")
    chains.append(f"[{cur}]" + ",".join(tail) + "[vout]")

    # ---- audio -----------------------------------------------------------
    audio_out = False
    src_mix: str | None = None
    if opts.keep_audio:
        alabels: list[str] = []
        for i, seg in enumerate(segs):
            ramp_wav = (opts.ramp_audio or {}).get(i)
            if ramp_wav is not None:
                k = nxt; nxt += 1
                inputs += ["-i", str(Path(ramp_wav).resolve())]
                edge = min(0.015, seg.duration / 4)
                chain = (f"[{k}:a]aresample=48000,apad,atrim=duration={seg.duration:.4f},asetpts=N/SR/TB,"
                         f"afade=t=in:d={edge:.4f},afade=t=out:st={max(0.0, seg.duration - edge):.4f}:d={edge:.4f}"
                         f"[a{i}]")
                label = f"a{i}"
            else:
                chain, label = _audio_chain(seg_input[i], seg, opts,
                                            None if has_src_audio[i] else silent_idx,
                                            seek=_seek(seg))
            chains.append(chain)
            alabels.append(label)
        chains.append("".join(f"[{l}]" for l in alabels)
                      + f"concat=n={len(alabels)}:v=0:a=1,"
                        "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                        f"apad,atrim=duration={plan.duration:.4f},"
                        f"volume={opts.source_gain_db:.2f}dB[asrc]")
        src_mix = "[asrc]"
        audio_out = True

    if music_idx is not None:
        delay = max(0.0, min(opts.music_delay, plan.duration))
        heard = max(0.0, plan.duration - delay)
        if opts.music_fade_out is None:
            fade_out = max(0.4, min(1.2, plan.duration * 0.08))
        else:
            fade_out = max(0.0, min(opts.music_fade_out, heard))
        # A track that runs out before the reel ends fades where it really ends,
        # not after it (it used to stop dead), and is padded with silence.
        avail = opts.music_available if opts.music_available is not None else heard
        plays = max(0.0, min(heard, avail))
        fade_out = min(fade_out, plays)
        steps = [
            f"[{music_idx}:a]atrim=duration={plays:.4f}",
            "asetpts=N/SR/TB",
            "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo",
        ]
        if fade_out > 0:
            steps.append(f"afade=t=out:st={max(0.0, plays - fade_out):.3f}:d={fade_out:.3f}")
        if delay > 0:
            ms = int(round(delay * 1000))
            steps.append(f"adelay={ms}|{ms}")
        steps += ["apad", f"atrim=duration={plan.duration:.4f}"]
        steps.append(f"volume={opts.music_gain_db:.2f}dB")
        chains.append(",".join(steps) + "[amus]")
        audio_out = True
        if src_mix:
            if opts.duck:
                chains.append("[asrc]asplit=2[asrc1][askey]")
                chains.append("[amus][askey]sidechaincompress=threshold=0.05:ratio=8:"
                              "attack=20:release=400:makeup=1[aducked]")
                chains.append("[asrc1][aducked]amix=inputs=2:duration=first:normalize=0[amixed]")
            else:
                chains.append("[asrc][amus]amix=inputs=2:duration=first:normalize=0[amixed]")
            final_in = "[amixed]"
        else:
            final_in = "[amus]"
    else:
        final_in = src_mix

    if final_in:
        if opts.loudness is None:
            # Keep the gains as set. Normalising each render on its own flattens
            # any difference between two renders meant to be joined - a quiet
            # half came out louder than the loud one. Only stop it clipping.
            # latency=1: without it the limiter's 5 ms lookahead delayed the sound
            level = "alimiter=limit=0.891:level=0:latency=1"
        else:
            # loudnorm works at 192 kHz and drops its last partial frame
            level = f"loudnorm=I={opts.loudness}:TP=-1.5:LRA=11,aresample=48000"
        chains.append(f"{final_in}{level},apad,"
                      f"atrim=duration={plan.duration:.4f},asetpts=N/SR/TB[aout]")

    return inputs, ";".join(chains), audio_out


# ---------------------------------------------------------------------------
# Shots rendered on their own, in parallel, and cached
# ---------------------------------------------------------------------------
# The single-graph render joins shots with concat, so ffmpeg works through them
# one at a time and most cores sit idle (44% CPU on a 24-core laptop). Each
# shot's chain is independent, so each can render to its own lossless file,
# several at once; one final pass then joins them and applies the reel-wide
# look. Measured on a 28-shot 4K reel: 192 s -> 103 s, output SSIM 0.9994 to
# the single-graph render (the difference is the random grain). A shot whose
# chain and source are unchanged is reused, so a re-render after an edit only
# renders the shots that changed.

SHOT_CACHE_VERSION = "4"   # 2: the look moved into each shot; 3: exact frame counts; 4: accurate RGB round trip

# Format conversions ffmpeg inserts on its own (YUV <-> RGB around glow, light
# leaks, LUT blends) use swscale's fast path by default, which rounds with a
# bias: a 4:2:0 -> gbrp -> 4:2:0 round trip lost 3.5 levels of luma on real
# footage and 3.7 on testsrc2. These flags make the round trip exact (measured).
SWS_PREFIX = "sws_flags=accurate_rnd+full_chroma_int;"


def _progress(**fields) -> None:
    """Report render progress to the file named by REELMAKER_PROGRESS, if set
    (the Studio reads it to show time remaining). Written atomically."""
    path = os.environ.get("REELMAKER_PROGRESS")
    if not path:
        return
    import json, time
    fields.setdefault("at", time.time())
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(fields, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def _cache_root(opts: RenderOptions) -> Path:
    if opts.cache_dir is not None:
        return Path(opts.cache_dir)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".cache")
    return Path(base) / "reelmaker" / "shots"


def reel_damp(plan: EditPlan) -> float:
    """How far glow effects back off for this reel: everything tonal scales with
    how high-key the footage actually is."""
    total = sum(s.duration for s in plan.segments) or 1.0
    share = sum(s.duration * s.highlight_share for s in plan.segments) / total
    return vfx.look_damping(share)


def _shot_job(i: int, seg: Segment, plan: EditPlan, opts: RenderOptions, root: Path):
    """(cache file, ffmpeg args, graph text, cost estimate) for one shot."""
    seek = _seek(seg)
    a, b = frame_spans(plan.segments, opts.fps)[i]
    chain, label, length = _video_chain(i, seg, opts, plan.style, 0, {"damp": reel_damp(plan)}, seek=seek,
                                        nframes_out=b - a)
    chain = chain[: chain.rfind(f"[{label}]")] + "[o]"
    src = _source_input(seg, opts)
    st = seg.src.stat()
    key = hashlib.sha1("\n".join([
        SHOT_CACHE_VERSION, chain, " ".join(src[:-1]), str(seg.src.resolve()),
        str(st.st_size), str(st.st_mtime_ns), f"{opts.out_w}x{opts.out_h}@{opts.fps}",
    ]).encode("utf-8")).hexdigest()[:24]
    out = root / f"{key}.mkv"
    # Interpolated slow motion dominates; start the expensive shots first.
    slow = seg.ramp is not None or (seg.speed < 0.999 and not seg.is_still)
    cost = length * (12.0 if slow and opts.smooth_slowmo else 1.0)
    return out, src, chain, cost


def _render_shots(plan: EditPlan, opts: RenderOptions, *, verbose: bool = False) -> list[Path]:
    root = _cache_root(opts)
    root.mkdir(parents=True, exist_ok=True)
    jobs = [_shot_job(i, seg, plan, opts, root)
            for i, seg in enumerate(frame_aligned(plan.segments, opts.fps))]
    todo = [j for j in jobs if not j[0].exists()]
    for j in jobs:
        if j[0].exists():
            try:
                os.utime(j[0])                 # mark as recently used for pruning
            except OSError:
                pass
    cpus = os.cpu_count() or 4
    workers = opts.workers or max(2, min(8, cpus // 4))
    threads = max(2, cpus // workers)
    import threading, time
    lock = threading.Lock()
    cost_total = sum(j[3] for j in todo) or 1.0
    lengths = {j[0].stem: (plan.segments[k].lead_in + plan.segments[k].duration + plan.segments[k].tail_out)
               for k, j in enumerate(jobs)}
    state = {"done": len(jobs) - len(todo), "cost_done": 0.0, "started": time.time(),
             "running": {}, "finished": [], "queued": {j[0].stem: [lengths[j[0].stem], j[3]] for j in todo},
             "last": 0.0}
    def report(force=False):
        # each running shot reports how much of itself is written, so the Studio can
        # estimate from real speed (a slow-motion shot otherwise looks stalled)
        now = time.time()
        if not force and now - state["last"] < 0.5:
            return
        state["last"] = now
        _progress(stage="shots", shots_done=state["done"], shots_total=len(jobs),
                  cost_done=state["cost_done"], cost_total=cost_total, workers=workers,
                  running=[{"started": r[0], "written": r[1], "length": r[2], "cost": r[3]} for r in state["running"].values()],
                  finished=state["finished"][-40:], queued=list(state["queued"].values()),
                  stage_started=state["started"], reel_seconds=plan.duration)
    report(force=True)

    def one(job):
        out, src, chain, _ = job
        tmp = out.with_name(out.stem + ".part.mkv")
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, dir=str(root),
                                         encoding="utf-8") as fh:
            fh.write(SWS_PREFIX + chain)
            gfile = Path(fh.name)
        args = [FFMPEG, "-hide_banner", "-v", "error", "-nostats", "-y", "-progress", "pipe:1", *src,
                "-filter_complex_script", gfile.name, "-map", "[o]",
                "-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-threads", str(threads), str(tmp)]
        key = out.stem
        with lock:
            state["queued"].pop(key, None)
            state["running"][key] = [time.time(), 0.0, lengths[key], job[3]]
        p = subprocess.Popen(args, cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        err: list[bytes] = []
        th = threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True)
        th.start()
        for line in p.stdout:
            if line.startswith(b"out_time_us="):
                try:
                    sec = int(line.split(b"=", 1)[1]) / 1e6
                except ValueError:
                    continue
                with lock:
                    state["running"][key][1] = sec
                    report()
        p.wait()
        th.join()
        p.stderr = b"".join(err)
        with lock:
            r = state["running"].pop(key, None)
            if r and p.returncode == 0:
                state["finished"].append([round(time.time() - r[0], 2), r[2], r[3]])
        try:
            gfile.unlink()
        except OSError:
            pass
        if p.returncode != 0:
            tmp.unlink(missing_ok=True)
            tail = (p.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-12:]
            raise RuntimeError(f"rendering shot {out.stem} failed:\n" + "\n".join(tail))
        os.replace(tmp, out)
        with lock:
            state["done"] += 1
            state["cost_done"] += job[3]
            report(force=True)

    if todo:
        with cf.ThreadPoolExecutor(workers) as ex:
            list(ex.map(one, sorted(todo, key=lambda j: -j[3])))
    if verbose:
        print(f"  shots: {len(jobs) - len(todo)} reused, {len(todo)} rendered "
              f"({workers} at a time)")
    _prune_cache(root, opts.cache_gb, keep={j[0] for j in jobs})
    return [j[0] for j in jobs]


def _prune_cache(root: Path, budget_gb: float, keep: set[Path]) -> None:
    # A killed render (Studio cancel, a closed window) leaves half-written shots and
    # their filter graphs; nothing else ever removes them. Hours old is never live.
    import time
    for f in list(root.glob("*.part.mkv")) + list(root.glob("tmp*.txt")):
        try:
            if time.time() - f.stat().st_mtime > 6 * 3600:
                f.unlink()
        except OSError:
            pass
    files = sorted((f for f in root.glob("*.mkv") if not f.name.endswith(".part.mkv")),
                   key=lambda f: f.stat().st_mtime)
    total = sum(f.stat().st_size for f in files)
    limit = budget_gb * 1e9
    for f in files:
        if total <= limit:
            break
        if f in keep:
            continue
        try:
            total -= f.stat().st_size
            f.unlink()
        except OSError:
            pass


def render(plan: EditPlan, out_path: Path, opts: RenderOptions, *,
           verbose: bool = False, overwrite: bool = True) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    workdir = opts.ass_path.parent if opts.ass_path is not None else out_path.parent

    # lut3d is referenced by bare filename because ffmpeg runs with cwd=workdir;
    # a Windows absolute path would be mangled by the filtergraph parser.
    if opts.lut is not None:
        dst = Path(workdir) / Path(opts.lut).name
        if not dst.exists():
            shutil.copy(str(opts.lut), str(dst))
        opts = replace(opts, lut=dst)
    if opts.light_leaks > 0 and opts.leak_texture is None:
        tex = Path(workdir) / "_leak.png"
        vfx.LightLeak(opts.light_leaks).texture(tex, opts.out_w, opts.out_h)
        opts = replace(opts, leak_texture=tex)

    ramp_files: list[Path] = []
    if opts.keep_audio:
        made = {}
        for i, seg in enumerate(plan.segments):
            if seg.ramp is not None and not seg.is_still and probe(seg.src).has_audio:
                f = Path(workdir) / f"_ramp_audio_{os.getpid()}_{i}.wav"
                if ramp_audio(seg, f):
                    made[i] = f
                    ramp_files.append(f)
        if made:
            opts = replace(opts, ramp_audio=made)

    parallel = (opts.parallel and len(plan.segments) > 1
                and not (opts.sky is not None and opts.sky_masks))
    if parallel:
        shots = _render_shots(plan, opts, verbose=verbose)
        inputs, graph, has_audio = build_graph(plan, opts, prerendered=shots)
    else:
        inputs, graph, has_audio = build_graph(plan, opts)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False,
                                     dir=str(workdir), encoding="utf-8") as fh:
        fh.write(SWS_PREFIX + graph)
        graph_file = Path(fh.name)

    args = [FFMPEG, "-hide_banner", "-v", "error", "-stats" if verbose else "-nostats", "-y"]
    args += inputs
    args += ["-filter_complex_script", graph_file.name, "-map", "[vout]"]
    if has_audio:
        args += ["-map", "[aout]", "-c:a", "aac", "-b:a", opts.audio_bitrate,
                 "-ar", "48000", "-ac", "2"]
    else:
        args += ["-an"]
    # Instagram's published Reels spec: H.264 or HEVC, 4:2:0, closed GOP, moov atom
    # at the front, VBR at most 25 Mbps. The level follows the frame size and rate.
    pixels_per_s = opts.out_w * opts.out_h * opts.fps
    if opts.codec == "hevc":
        args += ["-c:v", "libx265", "-preset", opts.preset, "-tag:v", "hvc1", "-pix_fmt", "yuv420p"]
        x265 = ["colorprim=bt709", "transfer=bt709", "colormatrix=bt709", "no-open-gop=1",
                f"keyint={opts.fps * 2}", f"min-keyint={opts.fps}"]
        if opts.video_mbps:
            peak = opts.max_mbps or opts.video_mbps * 1.15
            x265 += [f"vbv-maxrate={int(peak * 1000)}", f"vbv-bufsize={int(peak * 1000)}"]
            args += ["-b:v", f"{opts.video_mbps}M"]
        else:
            args += ["-crf", str(opts.crf)]
        args += ["-x265-params", ":".join(x265)]
    else:
        level = "4.2" if pixels_per_s <= 1920 * 1080 * 60 else ("5.1" if pixels_per_s <= 4096 * 2304 * 30 else "5.2")
        args += ["-c:v", "libx264", "-preset", opts.preset, "-profile:v", "high", "-level", level,
                 "-pix_fmt", "yuv420p",
                 # The -color_* flags alone do not reach the H.264 VUI with this build,
                 # so x264 is told directly as well. Closed GOP for Instagram.
                 "-x264-params", "colorprim=bt709:transfer=bt709:colormatrix=bt709:open-gop=0"]
        if opts.video_mbps:
            # VBV with maxrate = bufsize = peak (default 1.15x the target). This bounds any
            # one second to bufsize + maxrate, not to maxrate: measured busiest seconds on
            # the Chandertal reel were 25.1 Mbps (1-pass, 20 target) and 34.1 (2-pass, 23/25).
            peak = opts.max_mbps or opts.video_mbps * 1.15
            args += ["-b:v", f"{opts.video_mbps}M", "-maxrate", f"{peak:.1f}M", "-bufsize", f"{peak:.1f}M"]
        else:
            args += ["-crf", str(opts.crf)]
    args += [
        "-r", str(opts.fps), "-g", str(opts.fps * 2), "-keyint_min", str(opts.fps),
        "-movflags", "+faststart", "-t", f"{plan.duration:.4f}",
        # Tag the output properly; untagged files are guessed at by players.
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
    ]
    if opts.threads:
        args += ["-threads", str(opts.threads)]
    args.append(str(out_path.resolve()))

    import threading, time
    track = bool(os.environ.get("REELMAKER_PROGRESS"))
    t_join = time.time()

    def run_pass(cmd: list[str], part: float, of: float):
        """Run ffmpeg; with progress on, report this pass as the `part`-th of `of` passes."""
        if not track:
            return subprocess.run(cmd, cwd=str(workdir), stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        cmd = [cmd[0], "-progress", "pipe:1"] + cmd[1:]
        p = subprocess.Popen(cmd, cwd=str(workdir), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        err: list[bytes] = []
        th = threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True)
        th.start()
        first = None                       # (time, seconds written) at the first output, so
        for line in p.stdout:              # ffmpeg's start-up does not count as encoding speed
            if line.startswith(b"out_time_us=") or line.startswith(b"out_time_ms="):
                try:
                    sec = int(line.split(b"=", 1)[1]) / 1e6
                except ValueError:
                    continue
                done = (part + sec / max(0.01, plan.duration)) / of * plan.duration
                if first is None and sec > 0:
                    first = (time.time(), done)
                _progress(stage="join", out_seconds=done, reel_seconds=plan.duration, stage_started=t_join,
                          first_at=first[0] if first else None, first_seconds=first[1] if first else None)
        p.wait()
        th.join()
        class _P: pass
        r = _P(); r.returncode = p.returncode; r.stderr = b"".join(err)
        return r

    if track:
        _progress(stage="join", out_seconds=0.0, reel_seconds=plan.duration, stage_started=t_join)
    if opts.two_pass and opts.video_mbps:
        log = Path(workdir) / f"_2pass_{os.getpid()}"
        first = args[:-1] + ["-pass", "1", "-passlogfile", str(log), "-f", "null", "-"]
        proc = run_pass(first, 0, 2)
        if proc.returncode == 0:
            proc = run_pass(args[:-1] + ["-pass", "2", "-passlogfile", str(log), args[-1]], 1, 2)
        # x264 writes <passlogfile>-0.log*; ffmpeg's libx265 writes x265_2pass.log* in the work folder
        for f in list(Path(workdir).glob(log.name + "*")) + list(Path(workdir).glob("x265_2pass.log*")):
            try:
                f.unlink()
            except OSError:
                pass
    else:
        proc = run_pass(args, 0, 1)
    for f in [graph_file] + ramp_files:
        try:
            f.unlink()
        except OSError:
            pass
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-30:]
        raise RuntimeError("ffmpeg render failed:\n" + "\n".join(tail))
    return out_path


def music_offset(music: Path, needed: float, grid) -> float:
    total = probe_audio_duration(music)
    if total <= needed + 0.5:
        return 0.0
    if grid is not None and getattr(grid, "sections", None) is not None and grid.sections.size:
        for t in grid.sections:
            if 0.5 < t < total - needed:
                return float(grid.snap(t))
    return 0.0


def look_report(plan: EditPlan, style: Style, look: dict | None, args=None) -> dict:
    """What the automatic grade and look do to each shot, for the Studio's Look console."""
    opts = RenderOptions(look=look, motion_blur=not getattr(args, "no_motion_blur", False))
    L = resolve_look(opts, style)
    shots = []
    for n, seg in enumerate(plan.segments, 1):
        g = SCENE_GRADE.get(seg.scene) or {"sat": 1.0, "con": 1.0, "gamma": 1.0, "warm": 0.0}
        speed = seg.speed if seg.ramp is None else max(v for _, v in motion.keyframes(seg.ramp, seg.duration))
        auto_blur = max(2, min(5, int(round(speed * 2)))) if speed > 1.05 and seg.ramp is None else 0
        shots.append({
            "n": n, "file": seg.src.name, "scene": seg.scene, "hdr": bool(seg.is_hdr),
            "speed": round(float(seg.speed), 3), "ramp": seg.ramp is not None,
            "contrast_lift": round(1.0 + (style.contrast - 1.0) * vfx.contrast_damping(seg.highlight_share), 3),
            "highlight_curve": vfx.rolloff_amount(seg.highlight_share) > 0.01,
            "grade": {"saturation": round(g["sat"], 3), "contrast": round(g["con"], 3),
                      "gamma": round(g["gamma"], 3), "warmth": round(g["warm"], 3)},
            "motion_blur_frames": auto_blur,
        })
    d = style_look(style)
    return {"style": style.name, "defaults": {k: round(v, 3) for k, v in d.items()},
            # for the preview: the reel-wide glow back-off and the style's bloom
            "glow_damp": round(reel_damp(plan), 3), "bloom": round(style.bloom, 3),
            "effective": {k: L[k] for k in ("enabled", "auto_grade", "motion_blur", *LOOK_KEYS)},
            "shots": shots}

