# Development record

A running account of what was built, what broke, and why decisions were made the
way they were. The git history starts from the first working version; this file
records how that version came about, since it predates the repo.

## Build order

1. **Core editor** — clip analysis, beat detection, edit decisions, ffmpeg render
2. **Travel features** — faces, horizon/composition, EXIF and GPS, locations, scene grading, stills
3. **HEIC and camera RAW** — Python-side decode with an on-disk conversion cache
4. **Effects** — xfade transitions, optical-flow slow motion, LUTs, film look, sky replacement, motion tracking
5. **Draft previews** — fast low-resolution renders for auditioning looks
6. **First real footage** — a three-clip Himalayan trek set, which exposed most of the bugs below

## Bugs found and fixed

Recorded because several were silent — the output looked plausible and was wrong.

| Bug | Why it mattered |
|---|---|
| Tempo read 80 BPM on a 120 BPM track | The onset baseline window was longer than a beat, so the median filter treated the beat itself as baseline and erased it |
| `blend` opacity depends on the mode | In `normal` it weights the first input; in `screen` it is the effect amount. An earlier "fix" applied the normal-mode rule to screen blends, so halation, bloom and light leaks ran in reverse: the smallest setting gave almost full strength and 1.0 the weakest. Measured and corrected in Dec 2026 (0x40 screen 0xA0: opacity 0 → 0x40, 0.25 → 0x5e, 1 → 0xb8) |
| `blend` in screen mode ran on YUV | It screen-blended the chroma planes and threw the picture magenta. Compositing effects must run in RGB |
| `xfade` rejects mismatched timebases | `concat` emits its own; every shot and join now pins to the output frame rate |
| Beat grid quantised to integer lags | ~5 BPM per step at reel tempos; parabolic interpolation added, plus harmonic reinforcement to separate beat from bar |
| Phase locked onto the loudest onsets | A grid landing on half the offbeats scored well on a sum; scoring the median pulse strength fixed it |
| `--variants` produced identical files | The seed only perturbed shake, not shot selection |
| Composition zoom cropped 36% off vertical footage | The zoom buys vertical freedom when converting landscape; on native 9:16 it is pure loss |
| Chronological order ignored within a clip | With one location it silently degraded to best-first, so a long reveal played its ending first |
| Top-up pass ignored chronological scope | The extra shot was picked by score from the clip's start and appended to the end |
| Highlight effects blew out real footage | Tuned on synthetic clips with 12.9% of frame above threshold; real outdoor footage runs 31–67%. Fixed by scaling glow, contrast and a highlight shoulder to each shot's own brightness |
| HDR footage silently mangled | 10-bit HLG/BT.2020 was processed as if SDR BT.709: pale, desaturated (0.19 vs a correct 0.31), blue sky rendered flat white. Found only by checking stream metadata after a user said the output looked washed out |
| Output colour untagged | `-color_primaries`/`-color_trc` do not reach the H.264 VUI with this build; x264 needs `-x264-params` |
| Tonal grade applied after concat | One setting cannot serve a dark forest and a bright summit in one reel. Contrast and the shoulder are now per shot |
| Re-exported iPhone clips dated by export, not capture | Sharing or downloading a clip rewrites `creation_time` to the export date (64 of 125 clips on one trip read as 15 Dec). Apple's `com.apple.quicktime.creationdate` and ISO 6709 location survive, but were read second and not at all. Both are now preferred; a full timestamp in the filename overrides a generic `creation_time` that disagrees by more than a day. Video GPS went from 0 to 80 clips; 0 mismatches against an independent ffprobe extraction |
| Chronological order scrambled within a location | A location's slots were banded by each shot's offset *inside its own clip*, so clips interleaved: 1 s into a 12:27 take played before 5 s into a 10:00 one. Shots are now ordered on the journey (capture time, then in-clip offset). Measured on 376 real files, punchy style: inversions 39/150 → 0 (videos), 43/130 → 0 (one trip), 10/105 → 0 (one location); the one-clip control stayed at 0 |
| Journey cut short when shots < stops | With fewer slots than locations the allocator gave one each to the first stops and none to the rest. A 30 s reel of an 11-stop trip ended at stop 5 and never reached the destination. Slots are now spread across the whole route, first and last stop included |
| Forced hook removed the first stop | In chronological mode every slot was shared out first, then `--hook-clip` overwrote slot 0 - the first stop's only shot on short reels. The hook now takes slot 0 and the rest are shared out after it |
| `--hook-clip` silently ignored | The name was resolved against the working directory; a miss fell through to normal selection with no message. It is now matched against the loaded files by path or filename, and a miss is an error |
| Top-up rewound a clip already on screen | When nothing lay further on, the fill-in pass picked any window of the last stop - 17.5 s then 16.5 s of the same take, which reads as a glitch. It may still step back to a different clip, never to an earlier moment of one already shown. 0 same-clip rewinds in 462 shots across all styles |
| "Dissolve" transitions were a pixel dither | `xfade=dissolve` is not a crossfade: at its midpoint each pixel is wholly one input (2 distinct values on a flat-colour control; `fade` gives 1). The `--loop` tail and the cinematic, vlog and story pools now use `fade`. Found as speckle across the loop tail of a real reel, 15x the fine-detail energy of its other frames |
| Joined renders played their loudness backwards | A two-part reel cut from loud road to quiet lake, but each part was normalised to -14 LUFS on its own and the music always faded out: the calm half measured -13.8 dB against the road's -16.0, and the "hard stop" was a 0.8 s fade. `--loudness off`, `--music-fade-out 0` and `--music-delay` fix it; measured after: road -14.4 dB, silent second -42.9 dB, lake music -22.2 dB |
| A blend named in a shot list (`trans=smoothleft`) rendered as a hard cut | Only the automatic planner gave blends their overlap, and it could also overwrite a transition the list named. Shot lists now get the overlap from each clip's spare footage, or a cut with a warning when there is none; measured as an 8-frame blend centred on the beat |

## Things tried that did not work

Kept here so they are not attempted again.

- **Luma-histogram cut verification.** Intended to tell a whip pan from a real cut.
  Measured: real cuts scored *higher* histogram overlap (0.94) than the false
  positive (0.89). No separation; reverted.
- **Phase-correlation residual cut verification.** Shift-compensate the previous
  frame and measure what is left. It missed a real control cut and added a new
  false positive; reverted. `--cut-sensitivity` exposes the threshold instead.

Distinguishing a fast pan from a cut remains unsolved here.

- **Drop detection from onset strength alone.** Comparing the onset envelope in the
  bar after a downbeat with the bar before flagged 19 "drops" in 'I Remember' (the
  bar after every one-bar gap in a breakdown). Adding the four bars before cut it to
  two, but on the nature track it flagged 16 s and 24 s, where the track gets
  *quieter*, and missed the real +6 dB lift at 32 s. A loudness rise is now
  required as well; that finds exactly the real drop on both tracks.

## Speed ramps and punch-ins

How they were checked before shipping, per the rule in CLAUDE.md:

| Check | Result |
|---|---|
| Ramp timing, synthetic control (each frame shows its own frame number), smash/bounce/rush | Every output frame within 1 source frame of the planned curve (mean 0.3-0.5); measured speeds 2.11x fast / 0.44x slow against 2.2x / 0.4x planned; length exact (6.500 s) |
| Punch timing, synthetic grid control | All 11 pulses peak on the first frame at or after their beat, back to rest within 0.3 s; the drop pulse is 2.5x a downbeat's |
| Drop flash | +21 luma levels on the drop frame, decayed in 0.2 s; clipped pixels 0.03% worst frame against 0.02% without |
| Real reel ('I Remember' reveal, 22.4 s) | In-shot motion on downbeats against elsewhere: 1.23x without, 1.51x with. Sharpness median unchanged (1425 vs 1430). Length and every cut unchanged |
| Planner regressions | `hype` and `cinematic` with ramps next to blended transitions render at the same length as without |

Known limits:
- Motion scores are normalised within each clip, so automatic ramps cannot tell a
  still lake from a moving rider across clips. A still clip's busiest moment can
  still be chosen; set `ramp=` by hand when it matters.
- Optical-flow interpolation for the slow half is slow on 4K sources: the 22 s reel
  took 6.5 min against 75 s without ramps. `--no-smooth-slowmo` skips it (judders).
- With a clip's own sound kept, a ramped shot's audio follows the ramp by resampling,
  so its pitch rises and falls with the speed (tape-style).

## A note on the overbright report

A user reported the output looked overbright with unreadable detail. The first
diagnosis — highlight glow tuned on synthetic footage — was correct but
incomplete, and fixing it improved matters without fully explaining them. The
rest was an unhandled HDR conversion that nothing had checked, because the
pipeline never looked at stream colour metadata at all. Worth remembering: a
plausible cause that measurably improves things can still be only part of it.

## Stabilisation tuning

Added opt-in per-clip stabilisation. The first implementation embellished the
documented vidstab recipe with `interpol=bicubic` and a sharpening pass. Measured
against synthetic shake of known amplitude, the plain recipe removed 52% of it,
bicubic dropped that to 39% and the sharpening to 46%. Both additions were
removed.

Worth noting how this was caught: the first measurement attempt used a real
handheld pan as the test subject and produced incoherent results (20%, -43%,
24% across settings), because phase correlation on fast-panning foliage is too
noisy to measure against. Switching to a locked-off clip with synthetic shake of
known amplitude gave a clean signal immediately.

## Verification approach

Claims in the README are measured, not asserted — against generated footage with
known tempo, horizon position, camera roll, scene lighting and EXIF, and against
real footage by comparing output statistics to the source at matched timestamps.
When a heuristic cannot be shown to beat what it replaces, it does not ship.
