# Look data format (shared by the consoles, the master file and the renderer)

The look lives in the shared reel: `STUDIO.reel()` returns `{shots, music, look}`.
studio.js saves `look` into the master's `shots` section next to `shots` and `music`.
The Look console sets two things: the **film look** (reel-wide and per clip) and **motion blur**.
Anything missing means the default: no film look, motion blur "auto".

## Filters were removed (Dec 2026)
The filters (master switch, automatic per-clip grade, saturation, warmth, contrast, brightness,
vignette, sharpen, glow, grain, and the per-clip filters switch and grade) are gone from the
consoles and the preview. Older masters may still hold `look.enabled`, `look.auto_grade`,
`look.saturation` (and the other filter keys) or per-clip `fx.enabled`, `fx.grade`, `fx.custom`:
they are left in the data and ignored. The build ignores them too.

## Reel-wide: `reel.look`
```json
{
  "motion_blur": "auto",                                   // reel default for sped-up clips: "auto" | "light" | "off"
  "film": {"on": true, "name": "velvia_50", "value": 0.7}  // the reel's film look; missing = none
}
```

## Per clip: `shot.fx`
```json
{
  "motion_blur": "default",                 // "default" (follow reel) | "auto" | "light" | "off"
  "lut": {"name": "portra_400", "value": 0.6}   // see Film look below; missing = follow the reel
}
```
A missing `fx` means motion_blur "default" and the reel's film look. The consoles delete
`fx.motion_blur` when it is "default", `fx.lut` when the clip goes back to the reel's look,
and `fx` itself when it is empty.

## Film look (LUT)
`look.film = {"on": true, "name": "velvia_50", "value": 0.7}`: one of the film looks bundled with
reelmaker (`GET /api/luts` returns `{looks: [{id, title, desc, strength, url}], credit}`; files at
`/luts/<id>.cube`): `velvia_50`, `kodachrome_64`, `astia_100f`, `provia_100f`, `portra_400`.
`value` is the strength 0..1 (missing or invalid = 1). Choosing a look sets the strength to that
look's default `strength`.

Each clip has `shot.fx.lut`, one of:
- missing: the clip follows the reel's film look (none if the reel has none);
- `false`: no film look on this clip;
- `{"name": "<id>", "value": <0..1>}`: this clip's own look at its own strength, whatever the
  reel's look is (value missing or invalid = 1, clamped to 0..1; name must be a non-empty string).

The preview (`PFX.filmFor(reel, j)`) and the build resolve it the same way. The Look console's
per-clip table and the Shot console both offer "Reel look", "Off" and each look by title, with a
strength slider for a clip's own look.

## Finishing (colour pipeline, Dec 2026)
Applied by the renderer in 16-bit around the film look, with the filters off too.
No console sets these yet; the build passes them through when present.

Reel-wide, in `reel.look`:
```json
{
  "base": true,                            // automatic exposure correction per clip; false = off
  "highlights": true,                      // highlight shoulder after the look; false = off
  "halation": {"on": true, "value": 0.5},  // 0..1.5; missing = none
  "bloom": {"on": true, "value": 0.3}      // 0..1.5; missing = none
}
```
Per clip, in `shot.fx`: `"base": false` (no automatic exposure on this clip, written as
`base=off`), `"exposure": 0.3` (stops, -2..2, `exposure=+0.300`) and `"warmth": 0.1`
(log2 of the red/blue ratio, -1..1, `warmth=+0.100`). Zero or missing = none.
`GET /api/look_auto` reports each clip's measured correction as `base_ev`, and what
applies (with the nudges) as `exposure` and `warmth`.

## Motion blur
Motion blur blends frames on clips sped up beyond 1.05×. "auto" blends round(speed × 2) frames,
clamped to 2..5. "light" blends 2. "off" blends none. Never on ramped clips.
`PFX.effectiveLook(reel, j)` returns `{on: false, filter: "", blur}`: `blur` is the frame count;
`on` is always false now that there are no filters.

## Server endpoints (provided by the Studio server)
- `GET /api/luts`: the film looks, as above.
- `GET /api/look_auto`: per-clip values measured by the renderer. No console uses it since the
  filters were removed.

## Shot-list keys (what the master build writes; for reference)
`blur=auto|light|off`, `lut=off` (no film look on this clip), and the clip's own film look when
it has one. A shot with `"reverse": true` is written as `reverse=on`.
The reel's film look is passed as `--lut <file> --lut-strength <value>`.
