# -*- mode: python ; coding: utf-8 -*-
# ============================================================
# tps_scraper.spec — PyInstaller build recipe for TPS-Scraper.exe
# ============================================================
# Builds a single, windowed .exe that launches the scraper GUI.
#
#   pyinstaller --noconfirm tps_scraper.spec
#
# Notes:
# * The scraper drives the user's REAL Chrome over CDP, so we do NOT bundle
#   Playwright's Chromium — only the Playwright Python package + its Node
#   driver (collected below) are needed to talk to Chrome.
# * console=False => no black terminal window; the GUI shows its own progress.
# * onefile: a.binaries/a.datas are embedded directly in EXE() with no COLLECT.

from PyInstaller.utils.hooks import collect_all

datas, binaries, hiddenimports = [], [], []
for pkg in ("playwright", "openpyxl"):
    _d, _b, _h = collect_all(pkg)
    datas += _d
    binaries += _b
    hiddenimports += _h

hiddenimports += [
    "web_crawler",
    "web_crawler.cli",
    "web_crawler.gui",
    "web_crawler.chrome",
    "web_crawler.vpn",
    "web_crawler.browser_search",
    "web_crawler.extractor",
    "web_crawler.records",
    "web_crawler.storage",
    "web_crawler.config",
    "web_crawler.proxy_auth",
    "web_crawler.challenge",
    "web_crawler.cyber_search",
    "web_crawler.cyber_extractor",
    "web_crawler.fps_search",
    "web_crawler.fps_extractor",
    "web_crawler.form_fill",
    "web_crawler.form_input",
    "web_crawler.notify",
    "web_crawler.profiles",
    "web_crawler.timing",
]

a = Analysis(
    ["run_scraper.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="TPS-Scraper",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
