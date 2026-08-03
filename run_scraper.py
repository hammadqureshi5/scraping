# ============================================================
# run_scraper.py — PyInstaller entry point for the .exe
# ============================================================
"""Single entry point bundled into TPS-Scraper.exe.

It just launches the Tkinter GUI (web_crawler.gui.main), which drives the exact
same run pipeline (cli._run) as `python -m web_crawler` — so the packaged app
behaves identically to the command line, only with a window instead of flags.
"""

from web_crawler.gui import main

if __name__ == "__main__":
    main()
