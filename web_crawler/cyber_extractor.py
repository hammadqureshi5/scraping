# ============================================================
# cyber_extractor.py — Cyberbackgroundchecks data extraction
# ============================================================
"""Extract person data from cyberbackgroundchecks.com profile pages.

**This site has no Person JSON-LD.** Its detail pages carry only
BreadcrumbList / Organization / SiteNavigationElement blocks (verified live), so
unlike truepeoplesearch there is nothing structured to parse and the HTML *is*
the source. That's why this module is selector-driven rather than JSON-LD-first.

The selectors below are read off a real profile page
(``/detail/<name-slug>/<pid>``) and each one is semantic rather than positional:

    h1 .name-given      the person's name ("Age: 28" is a separate span, so
                        reading the whole h1 would corrupt the name)
    a.phone             each phone, e.g. "(817) 313-0540" (href="/phone/…";
                        there are no tel: links on this site, which is why the
                        old a[href^="tel:"] probe always came back empty)
    a.email             each email (href="/email/…"; likewise no mailto:)
    a.address-current   the current address, as two <span class="d-block"> lines:
                        "7793 Oak Dr" and "Mansfield, TX 76063 4618"
    a.address           previous addresses (Address History)
    .aka                other observed names

Re-derive these with tools/dump_search_form.py + a live search if the site
changes; the phone/email/address anchors are the first things to check.
"""

import json
import logging
import re

from web_crawler.records import (
    _digits, format_phone_blocks, normalize_last_reported, normalize_phone_type,
)

logger = logging.getLogger(__name__)

# Detail-page selectors (see the module docstring).
NAME_SELECTOR = 'h1 .name-given, .name-given'
AGE_SELECTOR = 'h1 .age, .age'
PHONE_SELECTOR = 'a.phone'
EMAIL_SELECTOR = 'a.email'
CURRENT_ADDRESS_SELECTOR = 'a.address-current'
PREVIOUS_ADDRESS_SELECTOR = 'a.address'

# "Mansfield, TX 76063 4618" -> city, state, 5-digit zip. The site appends a
# +4 segment separated by a space, so the zip is captured as the first 5 digits.
_CITY_STATE_ZIP = re.compile(
    r"^\s*(?P<city>[^,]+?)\s*,\s*(?P<state>[A-Za-z]{2}|[A-Za-z ]+?)\s*"
    r"(?P<zip>\d{5})?(?:\s*[-\s]\s*\d{4})?\s*$"
)

_MAX_ITEMS = 15  # cap on phones/emails/addresses joined into one cell

# Every phone with the detail lines the profile prints under it (verified live
# 2026-12-11): <h3><a class="phone">(254) 396-7944</a></h3> followed by
# <p><span class="phone-type">Wireless</span><span class="carrier">New Cingular
# Wireless PCS LLC - IL</span><span class="last-reported">Last reported in
# November of 2026</span></p> - already the client's sheet wording. The link's
# title, "(Wireless - New Cingular Wireless PCS LLC - IL)", is the fallback.
_PHONES_JS = r"""() => [...document.querySelectorAll('a.phone')].map(a => {
  const h = a.closest('h3, h4') || a.parentElement;
  const p = h ? h.nextElementSibling : null;
  const pick = sel => (p && p.querySelector(sel) ? p.querySelector(sel).innerText.trim() : '');
  return {number: (a.innerText || '').trim(), title: a.getAttribute('title') || '',
          type: pick('.phone-type'), carrier: pick('.carrier'),
          last_reported: pick('.last-reported')};
})"""
# Emails (verified live 2026-12-11) are no longer a.email links: the "Email
# Addresses" h2 is followed by plain <span class="d-inline"> items separated by
# "|" spans. Read the text of the block that holds that heading.
_EMAILS_JS = r"""() => {
  const out = [...document.querySelectorAll('a.email')].map(a => (a.innerText || '').trim());
  for (const h of document.querySelectorAll('h2, h3, h4')) {
    if (/^\s*email addresses?\s*$/i.test(h.innerText || '')) {
      out.push((h.parentElement || h).innerText || '');
    }
  }
  return out;
}"""
_EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def cyber_emails(chunks) -> list:
    """Pure: every email address in the texts read from the page (link texts and
    the "Email Addresses" block), first-seen order, case-insensitive de-dup."""
    out, seen = [], set()
    for chunk in chunks or []:
        for e in _EMAIL_IN_TEXT.findall(chunk or ""):
            e = e.strip(".")
            if e.lower() not in seen:
                seen.add(e.lower())
                out.append(e)
    return out


_TITLE_DETAIL = re.compile(r"\((?P<type>[^()]*?)\s+-\s+(?P<carrier>.+)\)\s*$")


def cyber_phone_entries(raw) -> list:
    """Pure: the phones read off a cyber profile -> entries for
    :func:`records.format_phone_blocks` (number / type / carrier / "Last
    reported in ..."), page order, one per number. Missing detail lines are
    taken from the link title when it has them; a bare number is still kept."""
    out, seen = [], set()
    for item in raw or []:
        if isinstance(item, str):
            item = {"number": item}
        number = clean_text(item.get("number", ""))
        key = _digits(number)
        if not number or not key or key in seen:
            continue
        seen.add(key)
        ptype = clean_text(item.get("type", ""))
        carrier = clean_text(item.get("carrier", ""))
        if not (ptype and carrier):
            m = _TITLE_DETAIL.search(item.get("title", "") or "")
            if m:
                ptype = ptype or clean_text(m.group("type"))
                carrier = carrier or clean_text(m.group("carrier"))
        entry = {"number": number}
        if ptype:
            entry["type"] = normalize_phone_type(ptype)
        if carrier:
            entry["carrier"] = carrier
        last = clean_text(item.get("last_reported", ""))
        if last:
            entry["last_reported"] = normalize_last_reported(last)
        out.append(entry)
        if len(out) >= _MAX_ITEMS * 2:
            break
    return out


def _empty_result() -> dict:
    """Return empty result dict with all possible fields."""
    return {
        "Agent Name": "", "Mailing Address": "", "Mailing City": "",
        "Mailing State": "", "Mailing Zip": "", "Phone Numbers": "",
        "Emails": "", "Agent Address": "",
    }


def clean_text(value: str) -> str:
    """Collapse the site's generous whitespace into a single-line string.

    The markup indents heavily inside headings, so a raw ``inner_text`` yields
    things like ``'Aaron Gutierrez\\n     \\n\\n     '`` — which then lands in the
    CSV verbatim."""
    return " ".join((value or "").split())


def strip_age(name: str) -> str:
    """Drop a trailing "Age: 28" from a heading that mixes name and age."""
    return re.sub(r"\s*Age:?\s*\d*\s*$", "", clean_text(name), flags=re.IGNORECASE).strip()


def split_city_state_zip(line: str) -> tuple:
    """Parse "Mansfield, TX 76063 4618" -> ("Mansfield", "TX", "76063").

    Returns ``("", "", "")`` when the line doesn't look like a city/state line.
    Pure, so the parsing rules are unit-tested rather than trusted."""
    match = _CITY_STATE_ZIP.match(clean_text(line))
    if not match:
        return "", "", ""
    return (match.group("city").strip(),
            match.group("state").strip(),
            (match.group("zip") or "").strip())


def parse_address_lines(lines: list) -> dict:
    """Turn an address anchor's ``span.d-block`` lines into output fields.

    Line 1 is the street; line 2 is "City, ST ZIP [+4]". A single-line address
    is treated as street-only, which is honest — better than guessing a city.
    """
    lines = [clean_text(line) for line in lines if clean_text(line)]
    result = {"street": "", "city": "", "state": "", "zip": "", "full": ""}
    if not lines:
        return result
    result["street"] = lines[0]
    if len(lines) > 1:
        city, state, zip_code = split_city_state_zip(lines[1])
        result["city"], result["state"], result["zip"] = city, state, zip_code
    result["full"] = ", ".join(lines) if len(lines) > 1 else lines[0]
    return result


async def _texts(page, selector: str, limit: int = _MAX_ITEMS) -> list:
    """Visible, de-duplicated, whitespace-cleaned texts for *selector*."""
    values = []
    try:
        locator = page.locator(selector)
        count = await locator.count()
        for i in range(min(count, limit)):
            text = clean_text(await locator.nth(i).inner_text())
            if text and text not in values:
                values.append(text)
    except Exception as e:
        logger.debug(f"[EXTRACT] Could not read {selector}: {e}")
    return values


async def _address_texts(page, selector: str, limit: int = _MAX_ITEMS) -> list:
    """Addresses for *selector*, one string per anchor, lines joined with ", ".

    Each address anchor wraps two ``<span class="d-block">`` lines (street, then
    "City, ST ZIP"). Reading the anchor's ``inner_text`` instead would rely on the
    site's CSS turning those spans into blocks — without it the lines run
    together as "559 County Road 108Venus, TX". Reading the spans is explicit."""
    values = []
    try:
        locator = page.locator(selector)
        count = await locator.count()
        for i in range(min(count, limit)):
            anchor = locator.nth(i)
            lines = [clean_text(line)
                     for line in await anchor.locator("span.d-block").all_inner_texts()]
            lines = [line for line in lines if line]
            text = ", ".join(lines) if lines else clean_text(await anchor.inner_text())
            if text and text not in values:
                values.append(text)
    except Exception as e:
        logger.debug(f"[EXTRACT] Could not read addresses for {selector}: {e}")
    return values


async def extract_from_json_ld(page) -> dict | None:
    """Extract person data from JSON-LD, including nodes nested in an ``@graph``.

    Kept because it costs nothing and the site could add Person markup, but note
    that today cyberbackgroundchecks ships **no** Person JSON-LD — only
    BreadcrumbList/Organization/SiteNavigationElement — so this returns None on
    every real profile page and the HTML path does the work."""
    try:
        json_ld_blocks = await page.evaluate("""
            () => {
                const scripts = document.querySelectorAll('script[type="application/ld+json"]');
                return Array.from(scripts).map(s => s.textContent);
            }
        """)
        if not json_ld_blocks:
            logger.debug("[EXTRACT] No JSON-LD blocks found")
            return None

        for block_text in json_ld_blocks:
            try:
                data = json.loads(block_text)
            except (json.JSONDecodeError, TypeError):
                continue
            person = _find_person(data)
            if person is not None:
                return _parse_person(person)
        return None
    except Exception as e:
        logger.error(f"[EXTRACT] JSON-LD error: {e}")
        return None


def _find_person(node, depth: int = 0):
    """Recursively locate a Person object in a JSON-LD structure.

    Walks ``@graph``/``mainEntity``/``itemListElement`` and plain nested dicts and
    lists alike — the site wraps its nodes in an ``@graph``, which a flat
    top-level check misses entirely."""
    if depth > 6:
        return None
    if isinstance(node, dict):
        node_type = node.get("@type")
        types = node_type if isinstance(node_type, list) else [node_type]
        if "Person" in [t for t in types if t]:
            return node
        for value in node.values():
            if isinstance(value, (dict, list)):
                found = _find_person(value, depth + 1)
                if found is not None:
                    return found
    elif isinstance(node, list):
        for item in node:
            found = _find_person(item, depth + 1)
            if found is not None:
                return found
    return None


def _parse_person(person: dict) -> dict:
    """Parse a Person JSON-LD object into our output format."""
    result = _empty_result()

    name = person.get("name", "")
    if not name:
        name = f"{person.get('givenName', '')} {person.get('familyName', '')}".strip()
    result["Agent Name"] = strip_age(name)

    addresses = person.get("address", [])
    if isinstance(addresses, dict):
        addresses = [addresses]
    if addresses and isinstance(addresses[0], dict):
        a = addresses[0]
        result["Mailing Address"] = clean_text(a.get("streetAddress", ""))
        result["Mailing City"] = clean_text(a.get("addressLocality", ""))
        result["Mailing State"] = clean_text(a.get("addressRegion", ""))
        result["Mailing Zip"] = clean_text(a.get("postalCode", ""))
    addr_strs = []
    for a in addresses:
        if isinstance(a, dict):
            parts = [a.get("streetAddress", ""), a.get("addressLocality", ""),
                     a.get("addressRegion", ""), a.get("postalCode", "")]
            addr_strs.append(", ".join(clean_text(p) for p in parts if p))
    result["Agent Address"] = " | ".join(addr_strs)

    phones = person.get("telephone", [])
    if isinstance(phones, str):
        phones = [phones]
    contact = person.get("contactPoint")
    for cp in (contact if isinstance(contact, list) else [contact or {}]):
        if isinstance(cp, dict) and cp.get("telephone"):
            phones.append(cp["telephone"])
    result["Phone Numbers"] = " | ".join(clean_text(p) for p in phones) if phones else ""

    emails = person.get("email", [])
    if isinstance(emails, str):
        emails = [emails]
    result["Emails"] = " | ".join(clean_text(e) for e in emails) if emails else ""

    logger.info(f"[EXTRACT] Parsed from JSON-LD: {result['Agent Name']} | "
                f"{len(phones) if phones else 0} phones | {len(emails) if emails else 0} emails")
    return result


async def extract_from_html(page) -> dict | None:
    """Extract the profile from the page's own markup (the working path here)."""
    try:
        result = _empty_result()

        names = await _texts(page, NAME_SELECTOR, limit=1)
        if names:
            result["Agent Name"] = strip_age(names[0])
        else:
            # Fall back to the page heading, minus the trailing "Age: 28".
            heading = await _texts(page, "h1", limit=1)
            result["Agent Name"] = strip_age(heading[0]) if heading else ""

        try:
            raw_phones = await page.evaluate(_PHONES_JS)
        except Exception as e:
            logger.debug(f"[EXTRACT] Phone details not readable: {e}")
            raw_phones = await _texts(page, PHONE_SELECTOR)
        phones = cyber_phone_entries(raw_phones)
        result["Phone Numbers"] = format_phone_blocks(phones)
        try:
            email_chunks = await page.evaluate(_EMAILS_JS)
        except Exception as e:
            logger.debug(f"[EXTRACT] Emails not readable: {e}")
            email_chunks = await _texts(page, EMAIL_SELECTOR)
        result["Emails"] = " | ".join(cyber_emails(email_chunks))

        # Current address: two span.d-block lines inside a.address-current.
        try:
            current = page.locator(CURRENT_ADDRESS_SELECTOR).first
            if await current.count() > 0:
                lines = await current.locator("span.d-block").all_inner_texts()
                if not lines:
                    lines = [await current.inner_text()]
                parsed = parse_address_lines(lines)
                result["Mailing Address"] = parsed["street"]
                result["Mailing City"] = parsed["city"]
                result["Mailing State"] = parsed["state"]
                result["Mailing Zip"] = parsed["zip"]
        except Exception as e:
            logger.debug(f"[EXTRACT] Current address not readable: {e}")

        # Agent Address: the current address, written like the other sites'
        # ("4109 Tulane St, Flower Mound, TX, 75022") - the client's sheet holds
        # one address there. Fall back to the first address on record.
        parts = [result["Mailing Address"], result["Mailing City"],
                 result["Mailing State"], result["Mailing Zip"]]
        result["Agent Address"] = ", ".join(p for p in parts if p)
        if not result["Agent Address"]:
            previous = await _address_texts(page, PREVIOUS_ADDRESS_SELECTOR, limit=1)
            result["Agent Address"] = previous[0] if previous else ""

        if result["Agent Name"] or result["Phone Numbers"]:
            logger.info(
                f"[EXTRACT] {result['Agent Name']!r} | "
                f"{len(phones)} phones ({sum(1 for p in phones if p.get('carrier'))} with "
                f"type/carrier/date) | "
                f"{len(result['Emails'].split(' | ')) if result['Emails'] else 0} emails | "
                f"{result['Mailing City']}, {result['Mailing State']} {result['Mailing Zip']}")
            return result
        logger.info("[EXTRACT] HTML extraction found no person data")
        return None
    except Exception as e:
        logger.error(f"[EXTRACT] HTML error: {e}")
        return None


async def extract_profile_data(page) -> dict | None:
    """Main extraction entry point for cyberbackgroundchecks.

    HTML-first, unlike the truepeoplesearch extractor: this site publishes no
    Person JSON-LD, so trying it first only ever costs a wasted round trip.
    JSON-LD is still consulted as a fallback in case the site adds it."""
    data = await extract_from_html(page)
    if data and (data.get("Agent Name") or data.get("Phone Numbers")):
        return data

    logger.info("[EXTRACT] HTML extraction empty, trying JSON-LD")
    return await extract_from_json_ld(page)
