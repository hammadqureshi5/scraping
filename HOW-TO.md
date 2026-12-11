# Address Lookup Tool — User Guide

A step-by-step guide for everyday use. **No technical knowledge required.**
You only do the **Setup** once. After that, every lookup is two double-clicks.

---

## Contents

1. [What you need before starting](#1-what-you-need-before-starting)
2. [One-time setup](#2-one-time-setup-do-this-once)
3. [Preparing your address list](#3-preparing-your-address-list)
4. [Running a lookup](#4-running-a-lookup)
5. [Reading your results](#5-reading-your-results)
6. [Retrying and continuing](#6-retrying-and-continuing)
7. [Troubleshooting](#7-troubleshooting)
8. [Quick reference card](#8-quick-reference-card)

---

## 1. What you need before starting

A few things must be installed on the computer **first**. These are installed by
hand, one time only:

| You install (once) | Where to get it | Notes |
|--------------------|-----------------|-------|
| **Windows 10 or 11** | — | The tool only runs on Windows. |
| **Python 3.10 – 3.14** | <https://www.python.org/downloads/> | Any of these works (3.14 included). During install, **tick "Add python.exe to PATH"**. |
| **Google Chrome** | <https://www.google.com/chrome/> | The tool uses your normal Chrome. |
| **NopeCHA extension** | Chrome Web Store | Solves the "verify you are human" checks automatically. You do **not** add it to your normal Chrome: the scraper uses its own Chrome profile (the `.chrome-profile` folder), and on the first run on a computer it opens the NopeCHA page in that window — click **Add to Chrome** once and the run continues by itself. |
| **Internet + proxy details** | Provided to you | A proxy address in the form `host:port` (for example `38.154.203.95:5863`). |

The tool then installs the rest **for you** during Setup (see next section) — you
do **not** install those by hand:

- The program's components (`playwright`, `openpyxl`)
- A dedicated browser engine (Chromium) it controls

---

## 2. One-time setup (do this once)

1. Confirm the items in Section 1 are installed — especially **Python** and
   **Chrome**. (NopeCHA is installed on the first run — see the table above.)
2. Open the tool's folder and **double-click `setup.bat`**.
3. A black window opens and installs everything automatically. This takes a few
   minutes the first time (it downloads a browser).
4. When you see **"Setup complete!"**, press any key to close the window.

That's it — you never need to run `setup.bat` again unless you move the tool to a
new computer.

> **If setup says no compatible Python was found:** install **Python 3.13 or 3.14** from the
> link above (tick "Add python.exe to PATH"), then run `setup.bat` again.

---

## 3. Preparing your address list

1. Open **`input.csv`** (it opens in Excel).
2. Keep the column titles in the first row. Fill in one address per row. The tool
   needs these columns:

   | Column | Example |
   |--------|---------|
   | Name | John Adams |
   | Property Address | 2612 Taylor St |
   | Property City | Commerce |
   | Property State | TX |

3. **Save and close** the file. (Important: if `input.csv` or `results.xlsx` is left
   open in Excel, the tool can't read/write it.)

---

## 4. Running a lookup

1. **Double-click `run_gui.bat`.** The **Address Lookup Tool** window opens.
2. Fill in the window:
   - **Input CSV** — already set to `input.csv`. (Use *Browse…* to pick a different file.)
   - **Rows start / end** — leave **blank** to do the whole list, or enter numbers to
     do part of it (e.g. start `1`, end `50`). *Tip: start with a small range like 1–5
     the first time to confirm everything works.*
   - **Proxy** — type the proxy address you were given, as `host:port`.
   - **Chrome profile** — the profile that has NopeCHA installed (your provider set this).
   - Leave **Resume** ticked. Leave **Retry previously failed rows** unticked (for now).
3. Click **Start scraping**.
4. **Chrome opens by itself and starts searching.**
   - ⚠️ Starting a run **closes any Chrome windows you already have open** — save your
     work in Chrome first.
   - If a puzzle / "verify you are human" appears, it is usually solved automatically.
     If it isn't, **click through it yourself in that Chrome window** — the tool waits.
5. Watch the **Progress** box for live updates.
6. When it finishes, it asks if you want to **open the results spreadsheet** — click **Yes**.

---

## 5. Reading your results

Results are saved to **`results.xlsx`** (and `results.csv`). There is **one row per
address** you searched. Key columns:

| Column | What it means |
|--------|---------------|
| **Target Name** | The person you searched for (from your list). |
| **Agent Name** | The person actually found on the website. |
| **Phone Numbers / Emails** | The contact details found. |
| **Match Score** | Confidence of the match (higher = better). |
| **Status** | Colour-coded — see below. |

**The `Status` column tells you how much to trust each row:**

| Colour | Status | Meaning |
|--------|--------|---------|
| 🟩 Green | **SUCCESS** | Confident match — good to use. |
| 🟨 Yellow | **LOW_CONFIDENCE** | Found something, but it may be the wrong person. **Please double-check** (compare *Target Name* vs *Agent Name*). |
| ⬜ Grey | **NOT_FOUND** | The website had no record for that address. |
| 🟥 Red | **FAILED** | The lookup couldn't finish (e.g. interrupted). You can retry these. |

There is also a **Summary** tab in the spreadsheet showing how many of each status.

---

## 6. Retrying and continuing

- **Stopping and restarting:** because **Resume** is ticked by default, if you stop
  the tool and run it again, it **continues where it left off** — finished rows are
  not repeated.
- **Retrying failures:** to re-attempt only the rows marked **FAILED**, open
  `run_gui.bat` again, tick **"Retry previously failed rows"**, and click Start.

### Running several scrapers at the same time

Three scraper profiles are ready: **p1**, **p2**, **p3**. Each has its own Chrome
window, its own log file (`scraper_p1.log` …) and starts on its own proxy. All of
them save into the same `results.csv`, safely.

**With the window (`run_gui.bat`):**

1. In **Scraper profiles**, select a profile. If its NopeCHA column says
   *not installed*, press **Install NopeCHA** and click *Add to Chrome* in the
   window that opens (once per profile).
2. Fill **Run settings** — site, rows *start* / *end*, and anything else — and
   press **Start scraper for selected profile**. A tab opens below with its
   live progress.
3. Select the next profile, give it **different rows**, press Start again.
   The window refuses overlapping rows or the same profile twice.
4. Each tab has **Pause**, **Stop after this row** (clean) and **Force stop**.
   Settings are remembered per profile. **Add profile…** creates more.
5. The green line at the top of each tab (and the **Connection now** column)
   shows which IP that scraper is using right now — the proxy, or your own IP.
   Tick **Use my own IP (no proxies, no rotation)** to skip proxies completely
   (same as `--direct` on the command line); the run then stops if the site
   blocks your IP, since there is nothing to switch to.

**With commands:**

1. **Once per profile**, install the CAPTCHA solver — a Chrome window opens on the
   NopeCHA page; click **Add to Chrome**:
   ```
   python -m web_crawler --scraper-profile p1 --setup-profile
   python -m web_crawler --scraper-profile p2 --setup-profile
   python -m web_crawler --scraper-profile p3 --setup-profile
   ```
2. **Start each scraper in its own PowerShell window**, each with **different
   rows**:
   ```
   python -m web_crawler --scraper-profile p1 --source fps --input input.csv --start 230 --end 260 --skip-vpn-check
   python -m web_crawler --scraper-profile p2 --source fps --input input.csv --start 261 --end 290 --skip-vpn-check
   python -m web_crawler --scraper-profile p3 --source fps --input input.csv --start 291 --end 320 --skip-vpn-check
   ```
   You don't need `--proxy`: each profile starts on its own proxy (set in
   `profiles.json`). Add `--proxy …` to choose a different one.
3. Watch all three Chrome windows for CAPTCHAs — each scraper waits for its own.

Rules: never give two scrapers the **same rows** or the **same profile** at the
same time. A new name (e.g. `--scraper-profile p4`) creates a new profile
automatically — run its `--setup-profile` first.

---

## 7. Troubleshooting

| Problem | What to do |
|---------|-----------|
| **Setup fails mentioning "greenlet" or "Visual C++"** | An old copy of the tool pinned Playwright 1.49. Update the tool (it now needs Playwright 1.55+) and run `setup.bat` again. |
| **"No compatible Python was found"** | Install **Python 3.13 or 3.14** (tick "Add python.exe to PATH"), then re-run `setup.bat`. |
| **`run_gui.bat` says "not set up yet"** | Run `setup.bat` first. |
| **The spreadsheet won't update** | `results.xlsx` (or `results.csv`) is open in Excel. **Close it**, then run again. |
| **Lots of CAPTCHAs / "verify you are human"** | Make sure **NopeCHA** is installed and turned on in the scraper's own Chrome window (the run checks this at start and opens the page if it is missing — new computer or Windows reinstall). If the CAPTCHA still reappears right after being solved, the proxy's IP is being rejected: switch to a residential proxy. Solve any it misses by hand in the Chrome window. |
| **Everything comes back NOT_FOUND or FAILED** | Check your internet and that the **proxy** address is correct and active. |
| **A row's Agent Name looks wrong / score is low** | That's why it's flagged **LOW_CONFIDENCE** — review it manually; the website may have listed a different person at that address. |
| **Something else** | Take a screenshot of the **Progress** box and send it for support. |

---

## 8. Quick reference card

```
FIRST TIME (once):
  1. Install Python  +  Chrome  (NopeCHA: one click on the first run)
  2. Double-click  setup.bat   →  wait for "Setup complete!"

EVERY LOOKUP:
  1. Put addresses in  input.csv  (save & close it)
  2. Double-click  run_gui.bat
  3. Enter proxy + row range  →  Start scraping
  4. Solve any CAPTCHA in the Chrome window if needed
  5. Open  results.xlsx  when it finishes

RESULTS:
  Green = good | Yellow = double-check | Grey = not found | Red = retry
```

---

*Need help? Send a screenshot of the Progress box. Your finished work is always saved
in `results.csv`, so nothing is lost if you stop and resume.*
