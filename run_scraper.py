# ============================================================
# run_scraper.py - PyInstaller entry point for the .exe
# ============================================================
"""Single entry point bundled into TPS-Scraper.exe.

- No arguments: open the GUI (web_crawler.gui.main).
- ``--cli <flags>``: run one scraper exactly like ``python -m web_crawler
  <flags>``. The GUI starts each scraper profile this way, as its own process,
  because a packaged .exe has no separate Python to run ``-m web_crawler``.
"""

import sys

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--cli":
        from web_crawler.cli import main as cli_main
        cli_main(sys.argv[2:])
    else:
        from web_crawler.gui import main
        main()
