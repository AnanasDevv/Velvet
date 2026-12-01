# Velvet

Sol's RNG macro for Windows — biome + aura alerts, auto-roll, auto-fishing,
potion crafting, merchant shopping, item use, recovery/rejoin, overlay status,
Discord webhooks and a plugin (mods) system.

Stack: **Python 3.14** (core, OCR worker, tkinter windows) + **JavaScript/CSS/HTML**
(the whole UI, served on 127.0.0.1 and shown in an Edge app window) + a bit of
**batch/cmd** glue. No game injection — it reads Roblox's own log for biome
detection and only ever simulates normal keyboard/mouse input.

## Run

`dist/Velvet/Velvet.exe` — everything is bundled (Python, libraries, OCR models).
Keep the folder as-is; data goes to `%LOCALAPPDATA%\VelvetMacro\data`
(drop an empty `portable` file next to `Velvet.exe` to keep data in the folder instead).

First launch may take a few seconds. The screen opens in an Edge app window;
closing that window closes Velvet.

## What's inside (src/)

- `app.py` — host: local web server + API, Edge window, feature engine, mods loader
- `web/` — the UI (`app.js` · `i18n.js` ko/en/ja · `style.css` · tutorials)
- `macro.py` — input automation, OCR dispatch, positions, status/banner windows
- `biome.py` — biome watcher: Roblox log → Rich-Presence → webhooks
- `fishing.py` · `sell.py` · `merchant.py` · `crafter.py` · `popping.py` — game features
- `ocr_proc.py` — separate OCR worker process (RapidOCR; Windows OCR fallback)
- `mods.py` — plugin system (`.velvet` files, same format as `.acxm`)
- `tools/make_assets.py` — regenerates icon/background

## Credits & license

Velvet is a reworked edition of **Acrux** by 얼로니 & Acrux contributors,
released under **GNU GPL-2.0** — same license applies here, see `LICENSE`.
The velvet theme, branding, icon and Windows-3.14 build support were added on top.

## Build from source

Needs Python 3.14 (needs onnxruntime/rapidocr wheels):

```
py -3.14 -m pip install numpy opencv-python mss pillow onnxruntime rapidocr-onnxruntime websocket-client winrt-runtime winrt-Windows.Media.Ocr winrt-Windows.Graphics.Imaging winrt-Windows.Storage.Streams pyinstaller
py tools/make_assets.py            (optional, only when icon/bg change)
cd src && py -3.14 -m PyInstaller --noconfirm --clean --onedir --windowed --name Velvet --icon icon.ico ^
  --add-data "web;web" --add-data "fonts;fonts" --add-data "icon.ico;." --add-data "icon-night.ico;." --add-data "ocr_proc.py;." ^
  --collect-all rapidocr_onnxruntime --collect-all onnxruntime ^
  --hidden-import winrt.windows.media.ocr --hidden-import winrt.windows.graphics.imaging ^
  --hidden-import winrt.windows.storage.streams --hidden-import winrt.windows.foundation ^
  --hidden-import winrt.windows.globalization --hidden-import websocket app.py
```

Keep the output folder free of `;` in its path (Windows DLL search quirk).
