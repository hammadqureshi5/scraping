# ============================================================
# cyber_extractor.py — Cyberbackgroundchecks data extraction
# ============================================================
"""Extract person data from cyberbackgroundchecks.com profile pages.

This module handles the specific HTML structure and data fields available
on cyberbackgroundchecks.com, which may differ from truepeoplesearch.com.
"""

import json
import logging

logger = logging.getLogger(__name__)


def _empty_result() -> dict:
    """Return empty result dict with all possible fields."""
    return {
        "Agent Name": "", "Mailing Address": "", "Mailing City": "",
        "Mailing State": "", "Mailing Zip": "", "Phone Numbers": "",
        "Emails": "", "Agent Address": "",
    }


async def extract_from_json_ld(page) -> dict | None:
    """Extract person data from JSON-LD structured data on a profile page."""
    try:
        json_ld_blocks = await page.evaluate("""
            () => {
                const scripts = document.querySelectorAll('script[type="application/ld+json"]');
                return Array.from(scripts).map(s => s.textContent);
            }
        """)
        if not json_ld_blocks:
            logger.warning("[EXTRACT] No JSON-LD blocks found")
            return None

        for block_text in json_ld_blocks:
            try:
                data = json.loads(block_text)
                # Look for Person type
                if isinstance(data, dict):
                    if data.get("@type") == "Person":
                        return _parse_person(data)
                    # Check nested structures
                    for key in ("mainEntity", "about", "itemListElement"):
                        if key in data and isinstance(data[key], (dict, list)):
                            if isinstance(data[key], dict) and data[key].get("@type") == "Person":
                                return _parse_person(data[key])
                            if isinstance(data[key], list):
                                for item in data[key]:
                                    if isinstance(item, dict) and item.get("@type") == "Person":
                                        return _parse_person(item)
                elif isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict) and item.get("@type") == "Person":
                            return _parse_person(item)
            except json.JSONDecodeError:
                continue
        return None
    except Exception as e:
        logger.error(f"[EXTRACT] JSON-LD error: {e}")
        return None


def _parse_person(person: dict) -> dict:
    """Parse a Person JSON-LD object into our output format."""
    result = _empty_result()

    # Name
    name = person.get("name", "")
    if not name:
        name = f"{person.get('givenName', '')} {person.get('familyName', '')}".strip()
    result["Agent Name"] = name

    # Address
    addresses = person.get("address", [])
    if isinstance(addresses, dict):
        addresses = [addresses]
    if addresses and isinstance(addresses[0], dict):
        a = addresses[0]
        result["Mailing Address"] = a.get("streetAddress", "")
        result["Mailing City"] = a.get("addressLocality", "")
        result["Mailing State"] = a.get("addressRegion", "")
        result["Mailing Zip"] = a.get("postalCode", "")
    # Build full address string
    addr_strs = []
    for a in addresses:
        if isinstance(a, dict):
            parts = [a.get("streetAddress", ""), a.get("addressLocality", ""),
                     a.get("addressRegion", ""), a.get("postalCode", "")]
            addr_strs.append(", ".join(p for p in parts if p))
    result["Agent Address"] = " | ".join(addr_strs)

    # Phone numbers
    phones = person.get("telephone", [])
    if isinstance(phones, str):
        phones = [phones]
    contact = person.get("contactPoint")
    for cp in (contact if isinstance(contact, list) else [contact or {}]):
        if isinstance(cp, dict) and cp.get("telephone"):
            phones.append(cp["telephone"])
    result["Phone Numbers"] = " | ".join(phones) if phones else ""

    # Emails
    emails = person.get("email", [])
    if isinstance(emails, str):
        emails = [emails]
    result["Emails"] = " | ".join(emails) if emails else ""

    logger.info(f"[EXTRACT] Parsed: {name} | {len(phones) if phones else 0} phones | {len(emails) if emails else 0} emails")
    return result


async def extract_from_html(page) -> dict | None:
    """Fallback: Extract data from HTML elements on the profile page."""
    try:
        result = _empty_result()

        # Name - try various selectors
        name_selectors = [
            'h1', '.profile-name', '.person-name', '.name-header',
            '[class*="name"]', '.header-name'
        ]
        for sel in name_selectors:
            try:
                el = page.locator(sel).first
                if await el.is_visible(timeout=1000):
                    result["Agent Name"] = (await el.text_content()).strip()
                    break
            except Exception:
                continue

        # Phone numbers
        try:
            phone_links = page.locator('a[href^="tel:"]')
            phones = []
            count = await phone_links.count()
            for i in range(min(count, 15)):
                t = (await phone_links.nth(i).text_content()).strip()
                if t:
                    phones.append(t)
            seen = set()
            result["Phone Numbers"] = " | ".join([x for x in phones if not (x in seen or seen.add(x))])
        except Exception:
            pass

        # Emails
        try:
            email_links = page.locator('a[href^="mailto:"]')
            emails = []
            count = await email_links.count()
            for i in range(min(count, 15)):
                t = (await email_links.nth(i).text_content()).strip()
                if t and "@" in t:
                    emails.append(t)
            seen = set()
            result["Emails"] = " | ".join([x for x in emails if not (x in seen or seen.add(x))])
        except Exception:
            pass

        # Address
        try:
            addr_selectors = [
                '.address', '.mailing-address', '.location',
                '[class*="address"]', '.profile-address'
            ]
            for sel in addr_selectors:
                el = page.locator(sel).first
                if await el.is_visible(timeout=1000):
                    addr_text = (await el.text_content()).strip()
                    if addr_text and len(addr_text) > 5:
                        result["Agent Address"] = addr_text.replace('\n', ' ').strip()
                        # Try to parse into components
                        if not result["Mailing Address"]:
                            parts = [p.strip() for p in addr_text.split(',')]
                            if len(parts) >= 1:
                                result["Mailing Address"] = parts[0]
                            if len(parts) >= 2:
                                result["Mailing City"] = parts[1]
                            if len(parts) >= 3:
                                last_part = parts[-1].split()
                                if len(last_part) >= 2:
                                    result["Mailing State"] = last_part[0]
                                    result["Mailing Zip"] = last_part[1]
                        break
        except Exception:
            pass

        # Check if we got any meaningful data
        if result["Agent Name"] or result["Phone Numbers"]:
            logger.info(f"[EXTRACT] HTML extraction success for: {result['Agent Name']}")
            return result
        logger.info("[EXTRACT] HTML extraction found no person data")
        return None
    except Exception as e:
        logger.error(f"[EXTRACT] HTML error: {e}")
        return None


async def extract_profile_data(page) -> dict | None:
    """Main extraction entry point for cyberbackgroundchecks."""
    # Try JSON-LD first
    data = await extract_from_json_ld(page)
    if data and (data.get("Agent Name") or data.get("Phone Numbers")):
        logger.info("[EXTRACT] JSON-LD extraction successful")
        return data

    # Fall back to HTML
    logger.info("[EXTRACT] JSON-LD failed or empty, trying HTML fallback")
    data = await extract_from_html(page)
    return data