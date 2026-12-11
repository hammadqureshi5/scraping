# ============================================================
# notify.py — get the operator's attention when a CAPTCHA appears
# ============================================================
"""Alert the person running the scraper the moment a CAPTCHA needs solving.

This exists because of how the run now behaves on truepeoplesearch: rather than
timing out and skipping the row, it *waits* until the challenge is solved. That
is only useful if the operator finds out promptly — otherwise the run sits
silently. So a challenge raises:

- a **Windows toast** (via PowerShell's built-in toast API — no extra packages),
- an **audible beep**, repeated while the wait continues so a room away still
  works, and
- the **Chrome window brought to the front**, since that is where the click has
  to happen.

Every channel degrades quietly: on a non-Windows box, or with sound disabled,
the run still proceeds and the log still carries the banner. Nothing here is
allowed to raise — a failed notification must never fail a row.
"""

import logging
import shutil
import subprocess
import sys

logger = logging.getLogger(__name__)

# Toast via the WinRT API that ships with Windows. Kept as a single -Command
# string so no temp file is needed; failures are ignored by the caller.
_TOAST_PS = r"""
try {{
  [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null
  $t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(
        [Windows.UI.Notifications.ToastTemplateType]::ToastText02)
  $texts = $t.GetElementsByTagName('text')
  $texts.Item(0).AppendChild($t.CreateTextNode('{title}')) | Out-Null
  $texts.Item(1).AppendChild($t.CreateTextNode('{body}')) | Out-Null
  $n = [Windows.UI.Notifications.ToastNotification]::new($t)
  [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{app}').Show($n)
}} catch {{ }}
"""


def should_beep_again(elapsed: float, last_beep: float, interval: float = 20.0) -> bool:
    """Pure: is it time for another audible nudge?

    A single beep at t=0 is missed by anyone not at the desk, and beeping every
    poll (every 3s) is intolerable — so re-alert on a slow interval for as long
    as the wait lasts."""
    if interval <= 0:
        return False
    return (elapsed - last_beep) >= interval


def _sanitize(text: str) -> str:
    """Make a string safe to embed in the PowerShell single-quoted literal."""
    return (text or "").replace("'", "''").replace("\r", " ").replace("\n", " ")[:180]


def toast(title: str, body: str, app: str = "TPS Scraper") -> bool:
    """Show a Windows toast. Returns True if the command was dispatched."""
    if not sys.platform.startswith("win"):
        return False
    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if not powershell:
        return False
    script = _TOAST_PS.format(title=_sanitize(title), body=_sanitize(body),
                              app=_sanitize(app))
    try:
        subprocess.Popen([powershell, "-NoProfile", "-NonInteractive", "-Command", script],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return True
    except Exception as e:
        logger.debug(f"[NOTIFY] Toast failed: {e}")
        return False


def beep(count: int = 3) -> bool:
    """Audible alert. Uses winsound on Windows, the terminal bell elsewhere."""
    try:
        if sys.platform.startswith("win"):
            import winsound
            for _ in range(max(1, count)):
                winsound.Beep(880, 220)
            return True
    except Exception as e:
        logger.debug(f"[NOTIFY] Beep failed: {e}")
    try:
        sys.stdout.write("\a" * max(1, count))
        sys.stdout.flush()
        return True
    except Exception:
        return False


async def focus_page(page) -> bool:
    """Bring the browser window/tab forward — the CAPTCHA is clicked there.

    ``bring_to_front`` is a CDP call, so it raises if the page has gone; that is
    swallowed because a notification must never fail the row."""
    try:
        await page.bring_to_front()
        return True
    except Exception as e:
        logger.debug(f"[NOTIFY] Could not focus the page: {e}")
        return False


async def captcha_detected(page, row_label: str = "", source: str = "",
                           hint: str = "") -> None:
    """Announce a CAPTCHA that is now blocking the run. *hint* names what this
    particular check needs (e.g. TPS's picture puzzle), when known."""
    where = f" ({source})" if source else ""
    body = hint or f"{row_label} is waiting — solve the CAPTCHA in the Chrome window."
    logger.warning("!" * 60)
    logger.warning(f"[CAPTCHA] ACTION NEEDED{where}: solve the CAPTCHA in the Chrome window.")
    if hint:
        logger.warning(f"[CAPTCHA] {hint}")
    logger.warning(f"[CAPTCHA] The run is PAUSED on {row_label or 'this row'} and will "
                   "continue the moment it clears.")
    logger.warning("!" * 60)
    toast(f"CAPTCHA needs solving{where}", body)
    beep(3)
    await focus_page(page)


async def captcha_still_waiting(page, elapsed: float, row_label: str = "") -> None:
    """Repeat nudge while the wait continues."""
    from web_crawler.timing import format_duration

    logger.warning(f"[CAPTCHA] Still waiting after {format_duration(elapsed)} — "
                   f"{row_label or 'the current row'} needs the CAPTCHA solved.")
    toast("CAPTCHA still waiting",
          f"Waiting {format_duration(elapsed)} for the CAPTCHA to be solved.")
    beep(2)


async def captcha_cleared(elapsed: float) -> None:
    """Confirm the run is moving again, and how long the wait cost."""
    from web_crawler.timing import format_duration

    logger.info(f"[CAPTCHA] Solved after {format_duration(elapsed)} — continuing.")
    beep(1)
