"""Shared pytest fixtures and fakes.

``FakePage`` mimics the small slice of the Playwright async API that the
page-state helpers and the JSON-LD extractor use, so those async functions can
be tested without a real browser.
"""

import re

import pytest


class FakePage:
    """Minimal async stand-in for a Playwright Page.

    Pass canned ``title`` / ``content`` strings and an optional list of
    ``json_ld`` block texts (returned by ``evaluate``).
    """

    def __init__(self, title="", content="", json_ld=None, raise_on=None, url="",
                 text=None):
        self._title = title
        self._content = content
        self._json_ld = json_ld if json_ld is not None else []
        # Visible text, as document.body.innerText would give it. Defaults to the
        # content with tags stripped, so a test can pass markup and still be
        # matched by the text-based checks.
        self._text = text if text is not None else re.sub(r"<[^>]+>", " ", content)
        # Set of method names that should raise, to exercise error paths.
        self._raise_on = raise_on or set()
        # Playwright exposes the current URL as a sync property; mirror that.
        self.url = url

    async def title(self):
        if "title" in self._raise_on:
            raise RuntimeError("boom")
        return self._title

    async def content(self):
        if "content" in self._raise_on:
            raise RuntimeError("boom")
        return self._content

    async def evaluate(self, script):
        if "evaluate" in self._raise_on:
            raise RuntimeError("boom")
        # browser_search.probe_page reads title/HTML/text/URL in one evaluate to
        # avoid serialising the whole DOM; answer it in that shape.
        if "document.title" in (script or ""):
            return {"title": self._title, "head": self._content[:6000],
                    "text": self._text[:20000], "url": self.url}
        return self._json_ld


@pytest.fixture
def fake_page():
    return FakePage
