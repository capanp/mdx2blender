# MDX → Blender

Fast, standalone **Warcraft III / DotA 1 (`.mdx` + `.blp`) to glTF 2.0 (`.glb`)** converter with a Linear-inspired monochrome GUI and one-click **Send to Blender** support — built for **Blender 4.x / 5.x** with zero Blender add-ons required.

<img width="500" height="420" alt="image" src="https://github.com/user-attachments/assets/aa83df19-8385-4f02-9b3e-1e7706ea25fc" />

## Features

- **Full MDX v800/v900/v1000 support** — meshes, normals, UVs, skeleton hierarchy (`BONE`/`HELP`/`ATCH`), vertex skinning weights, and all animation sequences (`SEQS`) exported as Blender NLA Actions.
- **Native BLP1 & BLP2 decoder** — pure-Python baseline JPEG, palettized, and DXT1/3/5 decoding embedded directly as RGBA PNGs inside `.glb`.
- **Accurate Team Color & Team Glow** — composites two-layer Warcraft III team-colored materials into clean opaque textures (12 player color presets) and generates radial emissive `TeamGlow` planes.
- **Built-in MPQ archive reader** — drop Warcraft III `.mpq` files (`war3.mpq`, `War3x.mpq`, `War3Patch.mpq`, `War3xlocal.mpq`) into `w3files/` to auto-resolve vanilla game textures (e.g. `HighElfArcher.blp`, `gutz.blp`).
- **One-click Blender import** — converts selected models and opens them straight in Blender with Material Preview enabled.
- **6 languages** — English, Türkçe, Español, Deutsch, Français, Русский (auto-detected from OS, switchable live).

## Quick Start (Windows `.exe`)

1. Download `MDX2Blender.exe` from **Releases**.
2. Place your `.mdx` and `.blp` files into the `input/` folder (optional: place Warcraft III `.mpq` archives in `w3files/` for built-in game textures).
3. Run `MDX2Blender.exe`, check the models you want, and click **Send to Blender** or **Convert to GLB**.

## Folder Structure

```text
MDX2Blender/
├── MDX2Blender.exe   # Standalone app (or mdx2glb.py)
├── input/            # Put .mdx and custom .blp textures here
├── output/           # Generated .glb files
└── w3files/          # (Optional) Warcraft III .mpq archives
```

## CLI Usage (Python 3.8+)

```bash
# Launch GUI (requires customtkinter)
python mdx2glb.py

# Batch convert input/ -> output/ (zero dependencies)
python mdx2glb.py --batch

# Convert a single model with custom options
python mdx2glb.py input/model.mdx output/model.glb --team-color blue --scale 0.01 --dump-textures
```

## Build `.exe` from Source

```bash
pip install customtkinter pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --noconsole --name MDX2Blender --collect-all customtkinter --distpath release mdx2glb.py
```
