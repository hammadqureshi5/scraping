# ============================================================
# records.py — Output schema, statuses, and pure record helpers
# ============================================================
"""Canonical output columns, row statuses, and small pure helpers shared by
the storage layer and the scraper. Nothing here touches the network or a
browser, so every function is directly unit-testable."""

import difflib
import logging
import re

logger = logging.getLogger(__name__)


def has_no_results_marker(text, markers) -> bool:
    """Pure: does *text* contain one of the site's "no results" phrases?

    Each marker must stand on its own — not glued to a preceding digit, letter,
    comma or period. A plain substring test made "0 records found" match inside
    "2**0 records found**", so every address with 10, 20, 30… results was saved as
    NOT_FOUND (caught live 2026-12-08: Ada Milby, "20 records found", recorded
    NOT_FOUND). Same trap for cyber's "0 results for" inside "30 results for"."""
    text_l = (text or "").lower()
    for marker in markers or ():
        if re.search(r"(?<![\w,.])" + re.escape(marker.lower()), text_l):
            return True
    return False

# Canonical output column order — shared by all CSV/xlsx writers.
# "Target Name" is the name requested in the input CSV; "Agent Name" is the
# name actually found on the matched profile — keeping both side by side lets
# you verify each location resolved to the right person.
OUTPUT_FIELDNAMES = [
    "Input Row #", "Target Name", "Source",
    "Property Address", "Property City", "Property State", "Property Zip",
    "Mailing Address", "Mailing City", "Mailing State", "Mailing Zip",
    "Phone Numbers", "Emails", "Agent Name", "Agent Address",
    "Match Score", "Status",
]

# Row statuses written to the 'Status' output column.
STATUS_SUCCESS = "SUCCESS"
STATUS_LOW_CONFIDENCE = "LOW_CONFIDENCE"
STATUS_NOT_FOUND = "NOT_FOUND"
STATUS_FAILED = "FAILED"
# The search data never made it into the site's form (or the site rejected it),
# so nothing was really searched. Kept distinct from NOT_FOUND — which asserts
# the site had no record — and from FAILED, which is a transport/page failure:
# an INPUT_ERROR row means "fix the input or the selectors, then re-run".
STATUS_INPUT_ERROR = "INPUT_ERROR"


def _is_site_email(email: str) -> bool:
    """True for the site's own contact addresses (e.g. the footer
    support@truepeoplesearch.com mailto link), which are page furniture,
    not data about the person being looked up."""
    return "truepeoplesearch.com" in email.lower()


# ── Phone blocks, in the format the client fills by hand ─────
# One block per phone, blank line between blocks — exactly the text TPS shows
# in a profile's "Phone Numbers" section (and what the client's sheet holds):
#
#     (573) 214-0875
#     LandLine/Services
#     Level 3 Communications LLC
#     Last reported in November of 2026
#
# Measured on the client's 760 hand-copied phones: 674 have all four lines; the
# rest are cut short (no "Last reported", sometimes no carrier).
# (A stray leading quote is tolerated: one hand-pasted cell started with `"`.)
_PHONE_LINE_RE = re.compile(r"^[\"'\s]*\(?(\d{3})\)?[\s.-]*(\d{3})[\s.-]*(\d{4})\b(.*)$")
PHONE_TYPES = ("landline/services", "landline", "wireless", "voip", "pager", "mobile")
# Lines that mean the phone section is over (next section's heading, etc.).
_SECTION_END_PREFIXES = (
    "email", "current address", "previous address", "past address", "address",
    "possible relatives", "relatives", "possible associates", "associates",
    "other observed names", "also seen as", "aka", "background report",
    "full background report", "criminal records report", "sponsored",
    "view all", "view full", "neighbors", "related to", "used to live",
)
_MONTHS = {m[:3].lower(): m for m in (
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December")}
_LAST_REPORTED_RE = re.compile(
    r"^last\s+reported\s+(?:in\s+)?([a-z]+)\.?\s+(?:of\s+)?(\d{4})\s*$", re.IGNORECASE)


# The client's sheet words line types the way TPS used to; the live site
# (Dec 2026) says "Landline" where the sheet says "LandLine/Services".
_PHONE_TYPE_WORDING = {
    "landline": "LandLine/Services",
    "landline/services": "LandLine/Services",
    "wireless": "Wireless",
    "mobile": "Wireless",
    "voip": "Voip",
    "pager": "Pager",
}


def normalize_phone_type(value: str) -> str:
    """Pure: a line type in the client's wording ("Landline" → "LandLine/Services").
    Unknown types are kept as the site words them."""
    v = (value or "").strip()
    return _PHONE_TYPE_WORDING.get(v.lower(), v)


def normalize_last_reported(line: str) -> str:
    """Pure: "Last reported Nov 2026" (the live site, Dec 2026) → "Last reported
    in November of 2026" (the client's sheet). Anything unrecognised is kept."""
    m = _LAST_REPORTED_RE.match((line or "").strip())
    if not m:
        return (line or "").strip()
    month = _MONTHS.get(m.group(1)[:3].lower())
    if not month:
        return line.strip()
    return f"Last reported in {month} of {m.group(2)}"


def _digits(number: str) -> str:
    d = re.sub(r"\D", "", number or "")
    return d[-10:]


def parse_phone_details(text: str) -> list:
    """Pure: parse a profile page's visible text into phone entries.

    Returns ``[{"number", "type", "carrier", "last_reported"}, ...]`` in page
    order, de-duplicated by number. Starts after the "Phone Numbers" heading when
    there is one (otherwise at the first phone line) and stops at the first line
    that cannot belong to a phone block, so the next section's text is never
    swallowed as a carrier."""
    lines = [ln.strip() for ln in (text or "").replace("\r\n", "\n").split("\n")]
    start = 0
    for i, ln in enumerate(lines):
        if ln.lower() in ("phone numbers", "phone number", "phones"):
            start = i + 1
            break

    # Two layouts are accepted, because both are real:
    #   client's sheet (older TPS):  number / type / carrier / "Last reported in July of 2021"
    #   live TPS, Dec 2026:          "number - Landline" / [Possible Primary Phone] /
    #                                "Last reported Jul 2021" / carrier
    # So inside a block the lines may come in either order; a block ends at the
    # next phone line, and the section ends at a heading or a line no block can
    # hold.
    entries, seen, cur = [], set(), None
    for ln in lines[start:]:
        if not ln:
            continue
        low = ln.lower()
        m = _PHONE_LINE_RE.match(ln)
        if m:
            number = f"({m.group(1)}) {m.group(2)}-{m.group(3)}"
            rest = m.group(4).strip(" -•|\t")
            cur = {"number": number, "type": "", "carrier": "", "last_reported": ""}
            if rest and rest.lower() in PHONE_TYPES:
                cur["type"] = normalize_phone_type(rest)
            if _digits(number) not in seen:
                seen.add(_digits(number))
                entries.append(cur)
            continue
        if cur is None:
            continue            # anything before the first phone line
        if low.startswith(_SECTION_END_PREFIXES):
            break
        if low.startswith("last reported"):
            if cur["last_reported"]:
                break           # a second date with no number: not a phone block
            cur["last_reported"] = normalize_last_reported(ln)
            continue
        if low in PHONE_TYPES and not cur["type"]:
            cur["type"] = normalize_phone_type(ln)
            continue
        if low.startswith(("primary", "possible primary", "current")) and len(ln) < 30:
            continue
        # FastPeopleSearch adds "First Reported Nov 2022" under each date; the
        # client's sheet keeps only the last-reported date, and taking it as the
        # carrier would drop the real carrier line that follows.
        if low.startswith("first reported"):
            continue
        if (cur["type"] or cur["last_reported"]) and not cur["carrier"] \
                and "@" not in ln and len(ln) <= 120:
            cur["carrier"] = ln
            continue
        break   # a line no phone block can contain: the section is over
    return entries


def format_phone_blocks(entries) -> str:
    """Pure: entries → the client's cell text (blocks split by a blank line)."""
    blocks = []
    for e in entries or []:
        if isinstance(e, str):
            e = {"number": e}
        lines = [e.get(k, "") for k in ("number", "type", "carrier", "last_reported")]
        lines = [ln for ln in lines if ln]
        if lines:
            blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def merge_phone_details(numbers, details) -> list:
    """Pure: combine the numbers found by the extractor (JSON-LD / links) with
    the parsed detail blocks. Page order of *details* wins; any number the
    extractor found that the text parse missed is kept as a bare block, so no
    phone is ever lost to a parsing gap."""
    merged = list(details or [])
    have = {_digits(e.get("number", "")) for e in merged}
    for n in numbers or []:
        n = (n or "").strip()
        if n and _digits(n) not in have:
            merged.append({"number": n})
            have.add(_digits(n))
    return merged


def _is_valid_record(result: dict) -> bool:
    """A record is only worth saving if we identified a person: a name or at
    least one phone number. A record with neither (e.g. just the site's footer
    email scraped off a 'no results' page) is a false positive."""
    return bool(result.get("Agent Name", "").strip()
                or result.get("Phone Numbers", "").strip())


def has_contact_data(record: dict) -> bool:
    """Pure: does a scraped profile carry anything the client can use — a phone,
    an email or an address? A record with only a name means the profile page was
    not really read (still rendering, an interstitial, a removed record), and
    saving it as SUCCESS hides a row that needs scraping again."""
    return any((record.get(k) or "").strip() for k in
               ("Phone Numbers", "Emails", "Agent Address", "Mailing Address"))


def score_name_match(target_name: str, candidate_name: str) -> float:
    """Blended name-similarity score in [0.0, 1.0] used to pick the best result
    card. Combines a difflib sequence ratio with a word-overlap ratio so that a
    candidate sharing all of the target's name parts scores highly even when the
    full strings differ (extra middle names, suffixes, etc.).

    Pure function — extracted from the old inline scoring so it can be tested
    and reused."""
    target = (target_name or "").lower().strip()
    candidate = (candidate_name or "").lower().strip()
    if not target or not candidate:
        return 0.0

    seq_score = difflib.SequenceMatcher(None, target, candidate).ratio()

    target_parts = target.split()
    parts_found = sum(1 for part in target_parts if part in candidate)
    part_score = parts_found / max(1, len(target_parts))

    return seq_score * 0.5 + part_score * 0.5


def make_status_record(row: dict, status: str, source: str = "tps") -> dict:
    """Build an output record carrying only the input fields plus a status,
    for rows that produced no extractable person (NOT_FOUND / FAILED). Saving
    these to results.csv gives resume a complete picture of what was attempted."""
    return {
        "Input Row #": row.get("Input Row #", ""),
        "Target Name": row.get("Target Name", ""),
        "Source": source,
        "Property Address": row.get("Property Address", ""),
        "Property City": row.get("Property City", ""),
        "Property State": row.get("Property State", ""),
        "Property Zip": "",
        "Status": status,
    }


def display_record(data: dict):
    """Print a formatted summary of the extracted data to the log."""
    logger.info("\n" + "═" * 50)
    logger.info(" MATCH FOUND")
    logger.info("═" * 50)
    logger.info(f" NAME:    {data.get('Agent Name', 'N/A')}")
    logger.info(f" PHONE:   {data.get('Phone Numbers', 'N/A')}")
    logger.info(f" EMAIL:   {data.get('Emails', 'N/A')}")
    logger.info(f" ZIP:     {data.get('Mailing Zip', 'N/A')}")

    addr = data.get("Mailing Address", "")
    city = data.get("Mailing City", "")
    state = data.get("Mailing State", "")
    zip_code = data.get("Mailing Zip", "")
    full_addr = f"{addr}, {city}, {state} {zip_code}".strip(", ")
    logger.info(f" ADDRESS: {full_addr or 'N/A'}")

    logger.info("═" * 50 + "\n")
