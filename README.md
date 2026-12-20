# MDX → Blender

**Warcraft III / DotA 1 (`.mdx` + `.blp`) to glTF 2.0 (`.glb`)** converter  GUI and one-click **Send to Blender** support — built for **Blender 4.x / 5.x** with zero Blender add-ons required.

<img width="500" height="420" alt="image" src="https://github.com/user-attachments/assets/aa83df19-8385-4f02-9b3e-1e7706ea25fc" />

## Features

- **Built-in MPQ archive reader** — drop Warcraft III `.mpq` files (`war3.mpq`, `War3x.mpq`, `War3Patch.mpq`, `War3xlocal.mpq`) into `w3files/` to auto-resolve vanilla game textures (e.g. `HighElfArcher.blp`, `gutz.blp`).
- **One-click Blender import** — converts selected models and opens them straight in Blender with Material Preview enabled.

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

# Convert a with cmd
python mdx2glb.py input/model.mdx output/model.glb --team-color blue --scale 0.01 --dump-textures
```

## Build `.exe` from Source

```bash
pip install customtkinter pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --noconsole --name MDX2Blender --collect-all customtkinter --distpath release mdx2glb.py
```
