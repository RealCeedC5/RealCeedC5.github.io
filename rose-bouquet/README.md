# Rose Bouquet: a procedural point-cloud sculpture

**Live:** https://realceedc5.github.io/rose-bouquet/

<p align="center"><img src="media/poster.jpg" width="360" alt="Red roses in white paper, with the code that builds them typed underneath"></p>

`rose_bouquet.py` builds a wrapped bouquet of 21 fully open roses and 8 rosebuds, all as oriented, coloured points. By default the roses are white (snow, ivory, cream, pearl and pale jade) in dusty-pink paper. The bouquet is centred on black and seen from slightly above, with a morpho butterfly at the top right.

The default `ref` style copies the reference image's texture: the render is cut into coarse colour blocks, and each block is written over with rows of tiny words naming the material underneath (`[]-rose`, `[]-paper`, `[]-leaf`, `[]-ribbon`, `[]-wing`).

No images or textures are used. Every petal, sepal, leaflet, paper fold and ribbon loop is a parametric sheet, sampled into about 7.5 million points.

## Run it

```bash
pip install numpy pillow          # ffmpeg is only needed for --video
python rose_bouquet.py                                   # ref-style still -> out/
python rose_bouquet.py --styles ref,smooth --video       # + smooth still + 10 s reveal animation
python rose_bouquet.py --flowers red --paper white --clip   # 9:16 clip: bouquet above, code typing below
python rose_bouquet.py --paper ivory                     # all-white bouquet in ivory paper
python rose_bouquet.py --flowers mixed                   # red and pink roses instead
python rose_bouquet.py --terminal --loop                 # live playback in a truecolor terminal
```

The script compiles its rasteriser loop with gcc, clang or cc the first time it runs and caches the result. Without a compiler it falls back to pure numpy, which is slower but gives the same images.

Timings below are on two CPU cores with the C rasteriser:

| task | time |
|---|---|
| build and light the scene | ~13 s |
| two 1440×1800 stills (2× supersampled) | ~7 s |
| 300-frame 1080×1350 video | ~2.5 min |

## Options

| option | default | what it does |
|---|---|---|
| `--flowers` | white | `white`, `red` (crimson, cherry, scarlet, ruby, wine) or `mixed` (reds and pinks) |
| `--paper` | pink | `pink` (as in the reference), `white` (with a red satin ribbon) or `ivory` |
| `--clip` | off | also render the 9:16 clip (1080×1920) with the code panel |
| `--clip-seconds` | 20 | clip length |
| `--styles` | ref | stills to write: `ref`, `glyph`, `smooth` (comma list) |
| `--seed` | 7 | rose placement, colour mix and petal variation |
| `--spacing` | 0.0055 | petal sample spacing; smaller means denser and slower |
| `--width/--height/--ss` | 1440/1800/2 | still size and supersampling |
| `--cell` | 5x8 | glyph cell size of the `glyph` style |
| `--video-style` | ref | `ref`, `glyph` or `smooth` |
| `--seconds/--fps/--workers` | 10/30/all cores | animation length, frame rate and parallelism |
| `--terminal-density` | 0.25 | share of the points used for terminal playback |

## How it works

The structure follows the code visible in the reference screenshot:

- **`Points.add(grid, normals, colour, material, order)`** accumulates samples. Each one has a position, normal, the albedo of both faces, a material, a reveal `order`, a splat size and a baked cavity term.
- **`sheet_normals(grid)`** gives the normals and sample spacing of every parametric sheet.
- **`flower_frame(axis, spin)`** gives each bloom its own frame on the dome, and `DOME_CENTER` anchors the arrangement.
- **`build_rose(points, axis, light, dark, spin, spacing, ...)`** builds one bloom. It places 27–30 petals on the golden angle (137.5°), and each petal is swept out from the receptacle:
  - The inner whorl is wide and curves inward over the centre, so it forms the tight spiral.
  - The middle whorl forms the cupped bowl, and its margins roll back into the pointed hybrid-tea outline.
  - The outer whorl opens almost flat, with strongly reflexed tips.
  - Neighbouring blooms tuck their petals under the rose in front, so they overlap without passing through each other.
- **Buds, leaves and stems:**
  - Rosebuds are tightly wrapped spirals, with reflexed sepals, a hip and a stem.
  - Rose leaves are compound, with serrated, folded leaflets and veins.
  - Cut stem ends show below the paper skirt.
- **Wrapping and ribbon:**
  - The wrapping is three nested layers of dusty-pink paper panels, each with pleats, pointed corners and rolled rims.
  - The panels are gathered at the neck and cut lower at the front, so the blooms spill over the paper.
  - Below the tie, a gathered paper skirt flares out.
  - A satin ribbon bow is tied at the neck, with open loops and V-cut tails.
- **Lighting** is computed once for the whole cloud:
  - It uses depth-map shadows from a key, a fill and a rim light, plus ambient occlusion from 18 directions.
  - Light passes through thin petals, and the shading of the petals is velvety.
- **Rendering:**
  - Points are splatted with depth testing.
  - Depth-based relief deepens the gaps between petals.
  - Tone mapping keeps the hue of bright pinks.
  - In the `ref` style the image is cut into blocks (width/135 px). Words naming each pixel's material are then written over it in small monospace type, with every row offset by three characters.
  - The `glyph` style instead redraws each 5×8 cell as a single coloured character.
- **Reveal animation:**
  - The paper rises first and the roses bloom from the crown outward. The ribbon follows, and then the butterfly flies in.
  - Each newly revealed point glints briefly, and the camera sways slowly.
  - To keep this cheap, shading is computed at 7 camera keyframes and blended between them.

## The clip

`--clip` renders a 1080×1920 video laid out like the reference:

- The bouquet reveal fills the top 1200 px.
- Below it, an editor panel types out excerpts of `rose_bouquet.py` itself, in time with the part being built:
  - `paper_panel` while the wrapping grows
  - `build_rose` and `petal_sheet` while the roses open
  - `build_ribbon` for the bow
  - `butterfly_points` as the butterfly flies in
- The panel shows real line numbers, VS Code-style syntax colours, soft-wrapped long lines and a typing cursor. The excerpts are read from the file at render time, so they always match the source.

The last frame is also saved as a PNG.
