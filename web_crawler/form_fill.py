# ============================================================
# form_fill.py — Browser-side helpers for typing into search forms
# ============================================================
"""The small async primitives both search flows use to put text into a page's
search inputs *and prove it went into the right box*.

Kept apart from the site flows because the same three problems show up on both
sites and are worth solving once:

- **Duplicate inputs.** Each homepage carries several copies of its search form
  (desktop/mobile layouts, sibling Name/Phone/Address tabs) whose inputs share
  names and placeholders. ``first_visible`` resolves a selector to the copy the
  user can actually see, instead of Playwright's DOM-order ``.first`` — which is
  usually a hidden one and makes ``fill()`` hang until it times out.
- **Typeahead overlays.** Both sites attach autocomplete widgets to the location
  boxes, and their dropdown can cover the submit button. ``fill_input`` closes it
  by *blurring* the field — never with Escape: the widget's Escape handler
  restores the value it remembers from before we typed, which (because
  ``fill()`` sets the value without the widget noticing) is the empty string. On
  truepeoplesearch that silently emptied the city box after every fill; blur and
  Tab both leave the typed value intact.
- **Silent misfills.** ``read_values`` reads the boxes back so the caller can
  compare against what it meant to type (see ``form_input.check_fields_landed``)
  and report a real error instead of submitting an empty form and recording the
  site's "no results" as fact.
"""

import logging

logger = logging.getLogger(__name__)


async def first_visible(scope, selector: str, timeout: int = 5000):
    """Return a locator for the first *visible* element matching *selector*, or
    None if every match is hidden (or there are none).

    Playwright's ``.first`` is DOM order, not visibility — on both target sites
    the first ``input[name="StreetAddress"]`` in the DOM belongs to a hidden
    panel, so ``.first.fill()`` waits for a box the user cannot see and dies
    with "element is not visible" after the full timeout. Scanning for the
    visible one is what makes the fill land in the active tab."""
    try:
        locator = scope.locator(selector)
        try:
            await locator.first.wait_for(state="attached", timeout=timeout)
        except Exception:
            pass  # nothing attached: fall through to the count()==0 path
        count = await locator.count()
    except Exception as e:
        logger.debug(f"[FILL] Could not resolve {selector!r}: {e}")
        return None

    for i in range(count):
        candidate = locator.nth(i)
        try:
            if await candidate.is_visible():
                return candidate
        except Exception:
            continue
    return None


async def fill_input(field, value: str, label: str = "field",
                     dismiss: str = "blur") -> bool:
    """Type *value* into *field*, clearing whatever was there first.

    Clicks the box before typing (so the site's JS sees focus, as it would for a
    real user), then closes the autocomplete dropdown according to *dismiss*:

    - ``"blur"`` (default) — ``el.blur()``: hides the suggestion list and keeps
      the typed value.
    - ``"none"`` — leave focus and any dropdown alone. Used on a retry, so a
      widget with an unusual blur handler can't be the reason a field reads back
      empty; the submit click then falls back to a forced click.

    Never Escape: see this module's docstring — the typeahead's Escape handler
    empties the box. Returns False (logged) instead of raising, so the caller can
    decide whether a retry or an error is appropriate.
    """
    try:
        await field.click(timeout=5000)
    except Exception:
        pass  # not fatal — fill() below focuses the element anyway
    try:
        await field.fill("")
        await field.fill(value)
    except Exception as e:
        logger.error(f"[FILL] Could not type into {label}: {e}")
        return False

    if dismiss == "blur":
        try:
            await field.evaluate("el => el.blur()")
        except Exception as e:
            logger.debug(f"[FILL] Could not blur {label}: {e}")
    return True


async def click_button(button, el_timeout: int, label: str = "button") -> bool:
    """Click *button*, retrying with ``force=True`` if the normal click is
    blocked. An open autocomplete dropdown can sit over a search button, and
    Playwright refuses to click through an overlay — the forced click is what
    gets the search submitted instead of failing the whole row."""
    try:
        await button.click(timeout=el_timeout)
        return True
    except Exception as e:
        logger.debug(f"[FILL] Normal click on {label} failed ({e}); forcing")
    try:
        await button.click(timeout=el_timeout, force=True)
        return True
    except Exception as e:
        logger.warning(f"[FILL] Could not click {label}: {e}")
        return False


async def read_values(fields: dict) -> dict:
    """Read back ``{label: locator}`` as ``{label: current value}``.

    A field that can't be read comes back as "" rather than raising, so the
    caller's comparison reports it as an empty box (which is the truth as far as
    the search is concerned)."""
    values = {}
    for label, field in fields.items():
        try:
            values[label] = (await field.input_value()).strip()
        except Exception as e:
            logger.debug(f"[FILL] Could not read {label}: {e}")
            values[label] = ""
    return values


async def site_error_message(page, selector: str) -> str:
    """Return the site's own visible validation message, or "".

    Both sites render one inline error element ("Please supply a valid address"
    / "Street address is required") and keep it ``display:none`` until it
    applies. Surfacing that text tells us the input reached the page but was
    rejected — a different failure from "the box was never filled", and the one
    the user asked to see reported."""
    try:
        locator = page.locator(selector)
        for i in range(min(await locator.count(), 5)):
            element = locator.nth(i)
            if await element.is_visible():
                text = ((await element.inner_text()) or "").strip()
                if text:
                    return " ".join(text.split())
    except Exception as e:
        logger.debug(f"[FILL] Error-message probe failed: {e}")
    return ""
