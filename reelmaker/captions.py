"""Burned-in captions as ASS subtitles, laid out for the Instagram Reels safe area."""
from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass
from pathlib import Path

# Reels chrome covers roughly the bottom 20% and the right edge, so text stays
# inside these margins.
PLAY_W, PLAY_H = 1080, 1920
MARGIN_L = 90
MARGIN_R = 190      # clear of the like/comment/share rail
MARGIN_V_BOTTOM = 430
MARGIN_V_LOWER = 330

STYLE_BLOCKS = {
    # name, font, size, primary, outline, border, shadow, align, marginV
    "pop": ("Pop", "Arial Black", 86, "&H00FFFFFF", "&H00101010", 7.0, 2.0, 5, 0),
    "subtitle": ("Sub", "Arial Black", 64, "&H00FFFFFF", "&H00101010", 5.0, 1.0, 2, MARGIN_V_BOTTOM),
    "lower-third": ("Lower", "Arial", 56, "&H00FFFFFF", "&H00151515", 3.5, 1.0, 1, MARGIN_V_LOWER),
    "hook": ("Hook", "Arial Black", 96, "&H00FFFFFF", "&H00101010", 8.0, 3.0, 8, 300),
    "place": ("Place", "Arial Black", 74, "&H00FFFFFF", "&H00101010", 6.0, 2.0, 5, 0),
    "track": ("Track", "Arial Black", 58, "&H00FFFFFF", "&H00101010", 5.0, 2.0, 5, 0),
}


@dataclass
class Cue:
    start: float
    end: float
    text: str
    style: str = "subtitle"
    pop: bool = True
    raw_tags: str = ""      # overrides the default animation when set


def _ts(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h:d}:{m:02d}:{s:05.2f}"


def _header() -> str:
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {PLAY_W}",
        f"PlayResY: {PLAY_H}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
    ]
    for key, (name, font, size, prim, outl, border, shadow, align, mv) in STYLE_BLOCKS.items():
        lines.append(
            f"Style: {name},{font},{size},{prim},&H000000FF,{outl},&H64000000,"
            f"-1,0,0,0,100,100,1.5,0,1,{border},{shadow},{align},"
            f"{MARGIN_L},{MARGIN_R},{mv},1"
        )
    lines += ["", "[Events]",
              "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    return "\n".join(lines)


def _wrap(text: str, width: int) -> str:
    return r"\N".join(textwrap.wrap(text.strip(), width=width) or [""])


def _escape(text: str) -> str:
    """Braces in user text would open an ASS override block ({\\b1} turns bold),
    and a backslash would start a code (\\N breaks the line, \\h is a space).
    ASS has no escape for a backslash, so an invisible word joiner (U+2060)
    goes after each one to keep it literal. Run this before _wrap, which adds
    the real \\N line breaks."""
    return (text.replace("\\", "\\\u2060")
            .replace("{", r"\{").replace("}", r"\}"))


def write_ass(cues: list[Cue], path: Path) -> Path:
    path = Path(path)
    out = [_header()]
    for cue in cues:
        style_name = STYLE_BLOCKS.get(cue.style, STYLE_BLOCKS["subtitle"])[0]
        width = 16 if cue.style in ("pop", "hook") else 24
        body = _wrap(_escape(cue.text), width)
        if cue.raw_tags:
            tags = cue.raw_tags
        elif cue.style == "place":
            # A location card slides up as it fades in - reads as a chapter mark.
            tags = (r"{\fad(140,200)\fsp4\move(540,1020,540,960,0,260)"
                    r"\fscx92\fscy92\t(0,260,\fscx100\fscy100)}")
        elif cue.pop:
            # Scale/fade pop-in: the thing that makes captions feel "edited".
            tags = r"{\fad(80,80)\fscx70\fscy70\t(0,130,\fscx104\fscy104)\t(130,200,\fscx100\fscy100)}"
        else:
            tags = r"{\fad(120,120)}"
        out.append(
            f"Dialogue: 0,{_ts(cue.start)},{_ts(cue.end)},{style_name},,0,0,0,,{tags}{body}"
        )
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return path


_SRT_TIME = re.compile(r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})")


def parse_srt(path: Path) -> list[Cue]:
    cues: list[Cue] = []
    blocks = re.split(r"\n\s*\n", Path(path).read_text(encoding="utf-8-sig").strip())
    for block in blocks:
        lines = [l for l in block.splitlines() if l.strip()]
        if len(lines) < 2:
            continue
        timing = next((l for l in lines if "-->" in l), None)
        if timing is None:
            continue
        stamps = _SRT_TIME.findall(timing)
        if len(stamps) < 2:
            continue
        def to_s(m):
            h, mi, s, ms = m
            return int(h) * 3600 + int(mi) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000
        # The text is what follows the timing line. Only the index before it is
        # dropped: a caption that is just "2024" is text, not an index.
        text = " ".join(lines[lines.index(timing) + 1:])
        cues.append(Cue(to_s(stamps[0]), to_s(stamps[1]), text))
    return cues


def chunk_script(text: str, total: float, *, start: float = 0.0,
                 words_per_card: int = 4, style: str = "pop") -> list[Cue]:
    """Spread a plain script across the reel, a few words at a time."""
    words = text.split()
    if not words:
        return []
    cards = [" ".join(words[i:i + words_per_card])
             for i in range(0, len(words), words_per_card)]
    span = max(0.1, total - start)
    per = span / len(cards)
    cues = []
    for i, card in enumerate(cards):
        s = start + i * per
        cues.append(Cue(s, s + per * 0.96, card, style=style))
    return cues


def beat_cues(lines: list[str], beats, total: float, *, style: str = "pop",
              start: float = 0.0) -> list[Cue]:
    """Place one caption per N beats so text lands with the cuts. Every line is
    placed at or after `start` (the end of a hook card)."""
    if not lines:
        return []
    marks = [b for b in (beats if beats is not None else []) if start - 0.01 <= b < total]
    if len(marks) < 2:
        return chunk_script(" ".join(lines), total, start=start, style=style)
    if len(lines) > len(marks):
        # More lines than beats: snapping would pile the extra lines onto the
        # last beat, all on screen at once. Give each line an equal share.
        per = max(0.1, total - start) / len(lines)
        return [Cue(start + i * per, start + i * per + per * 0.96, line, style=style)
                for i, line in enumerate(lines)]
    step = max(1, len(marks) // max(1, len(lines)))
    cues = []
    for i, line in enumerate(lines):
        s = marks[min(i * step, len(marks) - 1)]
        e = marks[min((i + 1) * step, len(marks) - 1)] if i + 1 < len(lines) else total
        if e <= s:
            e = min(total, s + 1.4)
        cues.append(Cue(float(s), float(e), line, style=style))
    return cues


def transcribe(audio: Path, *, model: str = "base") -> list[Cue]:
    """Auto-captions, if faster-whisper is installed. Returns [] when it is not."""
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except Exception:
        return []
    wm = WhisperModel(model, device="cpu", compute_type="int8")
    segments, _ = wm.transcribe(str(audio), vad_filter=True, word_timestamps=True)
    cues: list[Cue] = []
    for seg in segments:
        words = list(getattr(seg, "words", None) or [])
        if words:
            for i in range(0, len(words), 4):
                grp = words[i:i + 4]
                cues.append(Cue(grp[0].start, grp[-1].end,
                                " ".join(w.word.strip() for w in grp), style="pop"))
        else:
            cues.append(Cue(seg.start, seg.end, seg.text.strip(), style="pop"))
    return cues


def whisper_available() -> bool:
    try:
        import faster_whisper  # noqa: F401
        return True
    except Exception:
        return False


def place_cards(plan, *, hold: float = 1.7, style: str = "place") -> list[Cue]:
    """One card at the first shot of each location, held over the start of that shot."""
    cues: list[Cue] = []
    for seg in plan.segments:
        if not seg.place:
            continue
        if seg.is_hook or seg.new_place:
            start = seg.timeline_start + 0.08
            end = min(seg.timeline_start + seg.duration + 0.5, start + hold)
            if end - start > 0.5:
                cues.append(Cue(start, end, seg.place, style=style, pop=False))
    return cues


def tracked_cues(text: str, track, *, offset: tuple[int, int] = (0, -110),
                 fade: float = 0.25, style: str = "track") -> list[Cue]:
    """Pin text to a tracked point: one cue per sample, each with its own \\pos.

    ASS can only tween linearly between two points, so a real motion path has to
    be written out frame by frame.
    """
    if not track:
        return []
    cues: list[Cue] = []
    n = len(track)
    for i, (t, x, y) in enumerate(track):
        nxt = track[i + 1][0] if i + 1 < n else t + (track[-1][0] - track[0][0]) / max(1, n - 1)
        if nxt <= t:
            nxt = t + 0.02
        px = int(round(x * PLAY_W)) + offset[0]
        py = int(round(y * PLAY_H)) + offset[1]
        px = max(60, min(PLAY_W - 60, px))
        py = max(80, min(PLAY_H - 80, py))
        # Fade only on the first and last few samples.
        fin = 120 if i < 3 else 0
        fout = 120 if i >= n - 3 else 0
        tags = r"{\an5\pos(%d,%d)\fad(%d,%d)}" % (px, py, fin, fout)
        cues.append(Cue(t, nxt, text, style=style, pop=False, raw_tags=tags))
    return cues
