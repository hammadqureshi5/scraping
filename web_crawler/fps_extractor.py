# ============================================================
# fps_extractor.py — FastPeopleSearch profile page → our record
# ============================================================
"""Turn a fastpeoplesearch.com profile page into an output record.

Verified against a live profile (2026-12-09):

- One ``Person`` JSON-LD object carries ``name``, ``telephone`` (a list of every
  number) and ``homeLocation.address`` (the current address) — but no email.
- The visible text has the phone section in exactly the client's format, plus a
  "First Reported" line per phone, and an "Email Addresses" section::

      Phone Numbers
      for Jane Doe in Granbury, TX
      (817) 555-0101 (Current Cell)
      Wireless
      Last Reported Nov 2026
      First Reported Nov 2022
      New Cingular Wireless PCS LLC - GA
      ...
      Email Addresses
      for Jane Doe in Granbury, TX
      jane@example.com

  Unlike truepeoplesearch, the carrier is the full legal name — which is where
  the client's hand-filled sheet gets its "Southwestern Bell Telephone Company".

The record builder is pure (:func:`fps_person_record`) so it is tested against
fixtures; :func:`extract_fps_profile` only fetches the JSON-LD and the text.
"""

import json
import logging
import re

from web_crawler.records import (
    _is_site_email, _is_valid_record, format_phone_blocks, merge_phone_details,
    parse_phone_details,
)

logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def parse_email_section(text: str) -> list:
    """Pure: the emails listed under the profile's "Email Addresses" heading, in
    page order, de-duplicated. Stops at the first line that is not an email (the
    next section, e.g. "Also Known As")."""
    lines = [ln.strip() for ln in (text or "").replace("\r\n", "\n").split("\n")]
    out, seen, inside = [], set(), False
    for ln in lines:
        low = ln.lower()
        if low in ("email addresses", "email address", "emails"):
            # Every such heading, not only the first: a page that names the
            # section earlier (a jump menu, a summary line) would otherwise end
            # the scan before the real list and lose every email.
            inside = True
            continue
        if not inside:
            continue
        if not ln or low.startswith("for "):
            continue
        if not _EMAIL_RE.match(ln):
            inside = False
            continue
        if low not in seen and not _is_site_email(ln):
            seen.add(low)
            out.append(ln)
    return out


def merge_emails(*lists) -> list:
    """Pure: valid, de-duplicated (case-insensitive) emails from several sources,
    first-seen order, the site's own addresses dropped."""
    out, seen = [], set()
    for lst in lists:
        for e in lst or []:
            e = (e or "").strip()
            if e and _EMAIL_RE.match(e) and e.lower() not in seen and not _is_site_email(e):
                seen.add(e.lower())
                out.append(e)
    return out


def _find_person(blocks):
    for raw in blocks or []:
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue
        for item in (data if isinstance(data, list) else [data]):
            if isinstance(item, dict) and item.get("@type") == "Person":
                return item
            graph = item.get("@graph") if isinstance(item, dict) else None
            for g in graph or []:
                if isinstance(g, dict) and g.get("@type") == "Person":
                    return g
    return None


def fps_person_record(jsonld_blocks, page_text: str, h1: str = "",
                      dom_emails=None) -> dict | None:
    """Pure: build our output record from a profile's JSON-LD blocks (raw strings
    or parsed) and its visible text. *dom_emails* are the addresses read straight
    from the page's email section (``#email_section h3``), which does not depend
    on how the browser lays the two-column list out as text. Returns None when
    no person is identified."""
    person = _find_person(jsonld_blocks) or {}
    result = {
        "Agent Name": "", "Mailing Address": "", "Mailing City": "",
        "Mailing State": "", "Mailing Zip": "", "Phone Numbers": "",
        "Emails": "", "Agent Address": "",
    }

    name = (person.get("name") or "").strip()
    if not name:
        name = f"{person.get('givenName', '')} {person.get('familyName', '')}".strip()
    if not name and h1:
        name = h1.split("\n")[0].strip()
    result["Agent Name"] = name

    home = person.get("homeLocation") or {}
    addr = home.get("address") if isinstance(home, dict) else None
    if not addr:
        addr = person.get("address")
        if isinstance(addr, list):
            addr = addr[0] if addr else None
    if isinstance(addr, dict):
        result["Mailing Address"] = (addr.get("streetAddress") or "").strip()
        result["Mailing City"] = (addr.get("addressLocality") or "").strip()
        result["Mailing State"] = (addr.get("addressRegion") or "").strip()
        result["Mailing Zip"] = (addr.get("postalCode") or "").strip()
        parts = [result["Mailing Address"], result["Mailing City"],
                 result["Mailing State"], result["Mailing Zip"]]
        result["Agent Address"] = ", ".join(p for p in parts if p)

    phones = person.get("telephone") or []
    if isinstance(phones, str):
        phones = [phones]
    merged = merge_phone_details([p for p in phones if isinstance(p, str)],
                                 parse_phone_details(page_text))
    result["Phone Numbers"] = format_phone_blocks(merged)
    result["Emails"] = " | ".join(merge_emails(dom_emails, parse_email_section(page_text)))

    if not _is_valid_record(result):
        return None
    return result


_PAGE_JS = r"""() => ({
  jsonld: [...document.querySelectorAll('script[type="application/ld+json"]')].map(s => s.textContent),
  text: document.body ? document.body.innerText : '',
  h1: (document.querySelector('h1') || {}).innerText || '',
  emails: [...document.querySelectorAll('#email_section h3')].map(h => (h.innerText || '').trim()),
})"""


async def extract_fps_profile(page) -> dict | None:
    """Read the open FastPeopleSearch profile page into a record (one evaluate)."""
    try:
        raw = await page.evaluate(_PAGE_JS) or {}
    except Exception as e:
        logger.error(f"[EXTRACT] Could not read the profile page: {e}")
        return None
    record = fps_person_record(raw.get("jsonld"), raw.get("text", ""), raw.get("h1", ""),
                               raw.get("emails"))
    if record is None:
        logger.info("[EXTRACT] No person found on this page — discarding")
        return None
    n_phones = record["Phone Numbers"].count("\n\n") + 1 if record["Phone Numbers"] else 0
    n_emails = len([e for e in record["Emails"].split("|") if e.strip()])
    logger.info(f"[EXTRACT] Parsed: {record['Agent Name']} | {n_phones} phone(s) | "
                f"{n_emails} email(s)")
    return record
