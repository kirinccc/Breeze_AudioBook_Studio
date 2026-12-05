# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller config for the InkPaper Studio desktop shell.

Build with::

    .venv\\Scripts\\pyinstaller.exe --clean --noconfirm \\
        --distpath dist --workpath build packaging\\inkstudio.spec

The bundle intentionally omits heavy engine/user assets (ffmpeg binaries,
breeze-server, GGUF models, runtime config, voices and seed/data folders);
those are supplied by the user or downloaded on demand at runtime.
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

REPO_ROOT = Path(SPECPATH).resolve().parent
FRONTEND_DIST = REPO_ROOT / "frontend" / "dist"
FRONTEND_INDEX = FRONTEND_DIST / "index.html"
CONFIG_EXAMPLE = REPO_ROOT / "config.example.yaml"

if not FRONTEND_INDEX.is_file():
    raise SystemExit(
        "frontend/dist/index.html is missing; run "
        "`npm --prefix frontend run build` before packaging."
    )

# ---------------------------------------------------------------------------
# Data files and native libraries
# ---------------------------------------------------------------------------
datas = [(str(FRONTEND_DIST), "frontend/dist")]
binaries = []

if CONFIG_EXAMPLE.is_file():
    datas.append((str(CONFIG_EXAMPLE), "."))

_DATA_PACKAGES = (
    "webview",
    "pythonnet",
    "clr_loader",
    "pystray",
    "segno",
    "charset_normalizer",
)

for package in _DATA_PACKAGES:
    try:
        datas += collect_data_files(package)
    except Exception:
        pass
    try:
        binaries += collect_dynamic_libs(package)
    except Exception:
        pass

# ---------------------------------------------------------------------------
# Hidden imports
# ---------------------------------------------------------------------------
hiddenimports = [
    # uvicorn resolves these dynamically at runtime.
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    # pywebview / tray platform backends.
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
    "pystray._win32",
    # Helper scripts shipped next to the studio executable.
    "scripts",
    "scripts.bake_default_voices",
    "scripts.clean_dirty_casts",
    "scripts.import_voice_pack",
    # Application modules loaded through FastAPI/router indirection.
    "app",
    "app.main",
    "app.desktop_api",
    "app.task_manager",
    "app.pipeline.importer",
    "app.pipeline.exporter",
    "app.pipeline.voice_pack_importer",
    "desktop.supervisor",
    "desktop.bridge",
    "desktop.tray",
    "desktop.autostart",
    # Multipart parser module used by upload endpoints.
    "multipart",
    "python_multipart",
]

excludes = [
    "pytest",
    "_pytest",
    "tkinter",
    "matplotlib",
    "numpy",
    "scipy",
    "pandas",
    "faster_whisper",
    "ctranslate2",
]

# ---------------------------------------------------------------------------
# Strict heavy-asset exclusion
# ---------------------------------------------------------------------------
_FFMPEG_TOKENS = ("imageio_ffmpeg/binaries", "ffmpeg-win")
ENGINE_TOKENS = ("breeze-server.exe", ".gguf")
_USER_ASSET_TOKENS = ("/data/", "studio.db", "/voices/", "/seed_wavs/")


def _search_paths(item):
    """Yield the destination and source path of a PyInstaller TOC entry."""
    for value in (item[0], item[1]):
        yield str(value or "").replace("\\", "/").lower()


def _is_heavy_asset(item) -> bool:
    for path in _search_paths(item):
        if any(token in path for token in _FFMPEG_TOKENS):
            return True
        if path.endswith("ffmpeg.exe"):
            return True
        if any(token in path for token in ENGINE_TOKENS):
            return True
        if any(token in path for token in _USER_ASSET_TOKENS):
            return True
        if "config.yaml" in path and "config.example.yaml" not in path:
            return True
    return False


# ---------------------------------------------------------------------------
# Analysis / build
# ---------------------------------------------------------------------------
a = Analysis(
    [str(REPO_ROOT / "desktop" / "launcher.py")],
    pathex=[str(REPO_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

a.binaries = [item for item in a.binaries if not _is_heavy_asset(item)]
a.datas = [item for item in a.datas if not _is_heavy_asset(item)]

pyz = PYZ(a.pure)

ico_path = REPO_ROOT / "packaging" / "inkstudio.ico"

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="InkPaperStudio",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ico_path) if ico_path.is_file() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="InkPaperStudio",
)
