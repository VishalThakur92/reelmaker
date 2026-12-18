# Bundled film looks

Five film-stock looks for the Studio's Look console (and `--look`), converted from
[t3mujinpack](https://github.com/t3mujin/t3mujinpack) by João Almeida, which is MIT
licensed (see `LICENSE-t3mujinpack.txt`). The film names describe which stock each
look approximates; the project is not affiliated with Fujifilm or Kodak.

| File | Look | Default strength |
|---|---|---|
| `velvia_50.cube` | Fuji Velvia 50: deep skies, rich greens | 0.70 |
| `kodachrome_64.cube` | Kodak Kodachrome 64: rich, slightly moody | 1.00 |
| `astia_100f.cube` | Fuji Astia 100F: soft, gentle colour | 1.00 |
| `provia_100f.cube` | Fuji Provia 100F: clean, true to life | 0.50 |
| `portra_400.cube` | Kodak Portra 400: warm, airy | 0.50 |

How they were made: each HaldCLUT (level 12, 8-bit, sRGB display-referred input)
was resampled to a 33-point .cube. Against applying the HaldCLUT directly in
ffmpeg, on four frames of real footage: mean difference 0.5-0.6 of 255 levels,
99.9th percentile 3-7, worst pixel 4-11.

Default strengths keep bright mountain skies from clipping: at full strength on
bright overcast/sunbeam frames, Velvia added 2.5-7 % of frame at pure white,
Provia 7-11 %, Portra 15-19 %; Kodachrome and Astia added none.
