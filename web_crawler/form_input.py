# ============================================================
# form_input.py — Pure helpers for filling & verifying search input
# ============================================================
"""Everything about *what* we type into a site's search form and *how we prove
it landed*, with no browser or network involved — so all of it is unit-tested.

Both target sites keep several copies of their search form in one page (a
desktop set, a mobile set, and sibling tabs for Name/Phone/Email/Neighbors).
Several of those copies contain inputs with the *same* name/placeholder as the
Address form's, so a page-wide ``.first`` selector happily types the address
into a hidden — or worse, a *different tab's* — box. The search then runs with
empty or wrong criteria and the site answers "no results", which looks like a
data problem but is really a fill problem.

The defence is three-layered, and the pure parts live here:

1. ``city_state_query`` builds the one string both sites expect ("City, State").
   Cyber's own JS splits that field on the comma, so a missing comma makes the
   search invalid — never send a bare city.
2. ``check_fields_landed`` compares what we *meant* to type against what the
   inputs actually hold afterwards, and returns human-readable mismatches for
   the log (empty list == all good).
3. ``tps_address_url`` / ``cyber_address_path`` reproduce the URL each site's
   own submit handler builds, so we can (a) verify the page we landed on really
   searched our address and (b) navigate there directly if the form is
   unusable.
"""

import re
from urllib.parse import parse_qs, quote, quote_plus, unquote, urlsplit

TPS_RESULT_PATH = "/resultaddress"
CYBER_ADDRESS_PREFIX = "/address/"

# Trailing unit/suite designators. Needed because cyberbackgroundchecks drops
# the street into a URL *path* verbatim, so a "#260" makes everything after it a
# fragment and the request that reaches the server is truncated. When the full
# street can't be searched, retrying without the unit is what gets a real answer
# (the building's residents) instead of a guaranteed miss.
_UNIT_PATTERN = re.compile(
    r"[\s,]+(?:#\s*[\w-]+"
    r"|(?:apt|apartment|unit|ste|suite|rm|room|fl|floor|bldg|building|lot|trlr|space|spc)"
    r"\.?\s*#?\s*[\w-]+)\s*$",
    re.IGNORECASE,
)


def city_state_query(city: str, state: str) -> str:
    """The "City, State" string the location box wants, e.g. ``"Denton, Texas"``.

    The comma is load-bearing: cyberbackgroundchecks' own ``search()`` JS does
    ``city = value.substring(0, value.indexOf(","))`` and rejects the search as
    invalid when there is no comma. TPS is more forgiving but shows the same
    field. When only one of the two is present, we send just that one (with no
    dangling comma) and let the caller's verification decide if that's enough.
    """
    city = (city or "").strip().strip(",").strip()
    state = (state or "").strip().strip(",").strip()
    if city and state:
        return f"{city}, {state}"
    return city or state


def normalize_value(value: str) -> str:
    """Casefolded, whitespace-collapsed form used for all value comparisons, so
    "  624  W University Dr " and "624 W University Dr" compare equal."""
    return " ".join((value or "").split()).lower()


def check_fields_landed(expected: dict, actual: dict) -> list:
    """Compare intended input values against what the fields actually hold.

    *expected* and *actual* are ``{field_label: value}`` dicts with the same
    keys. Returns a list of human-readable mismatch descriptions — empty when
    every non-blank expected value is present in its field. Matching is
    substring-based (after :func:`normalize_value`) because the sites' typeahead
    widgets legitimately expand what you type ("Denton, TX" -> "Denton, TX,
    USA"); it must still be the value *we* asked for, in *that* field.

    This is the check that catches the classic failure: the city landing in the
    Name tab's location box while the Address form stays empty.
    """
    problems = []
    for label, want in expected.items():
        want_norm = normalize_value(want)
        got = actual.get(label, "")
        got_norm = normalize_value(got)
        if not want_norm:
            problems.append(f"{label}: nothing to type (input CSV value is blank)")
        elif not got_norm:
            problems.append(f"{label}: field is empty, expected {want!r}")
        elif want_norm not in got_norm:
            problems.append(f"{label}: field holds {got!r}, expected it to contain {want!r}")
    return problems


def address_fields_landed(address, city, state, street_val, city_val) -> bool:
    """True when the street box holds the street AND the location box holds both
    city and state. Thin boolean wrapper over :func:`check_fields_landed`, kept
    because the search flows and their tests read better with it.

    A blank city or state is a fail, not a pass: an address search needs both,
    and letting a half-filled location through is what produces a bogus
    "no results"."""
    if not (city or "").strip() or not (state or "").strip():
        return False
    return not check_fields_landed(
        {"Street Address": address, "City/State": city_state_query(city, state)},
        {"Street Address": street_val, "City/State": city_val},
    )


# ── truepeoplesearch.com ────────────────────────────────────
def tps_address_url(street: str, city: str, state: str,
                    base: str = "https://www.truepeoplesearch.com") -> str:
    """The address-results URL truepeoplesearch's own ``submitForm()`` builds:
    ``/resultaddress?streetaddress=<street>&citystatezip=<city, state>``.

    Used as the fallback when the Address tab can't be revealed, and to confirm
    that the results page we landed on searched *our* address."""
    return (f"{base}{TPS_RESULT_PATH}?streetaddress={quote_plus(street.strip())}"
            f"&citystatezip={quote_plus(city_state_query(city, state))}")


def tps_url_carries_query(url: str, street: str, city: str, state: str) -> bool:
    """True when *url* is a TPS address-results URL whose query really carries
    the street and city/state we asked for (extra params like ``&rid=`` are
    fine). This is the end-to-end proof that the form submitted our data — not
    an empty or stale form."""
    parts = urlsplit(url or "")
    if TPS_RESULT_PATH not in parts.path.lower():
        return False
    params = parse_qs(parts.query)
    got_street = normalize_value((params.get("streetaddress") or [""])[0])
    got_loc = normalize_value((params.get("citystatezip") or [""])[0])
    want_street = normalize_value(street)
    return bool(want_street) and want_street in got_street and (
        not normalize_value(city) or normalize_value(city) in got_loc)


# ── cyberbackgroundchecks.com ───────────────────────────────
def cyber_address_path(street: str, city: str, state: str) -> str:
    """Reproduce the path cyberbackgroundchecks' ``search('SearchByAddress')``
    builds: ``/address/<street>/<city>/<state>``, lowercased.

    Mirrors that JS transform exactly, including its quirks: the FIRST ``--``
    becomes ``-``, remaining hyphens become ``~``, spaces become ``-``, and
    commas/periods are stripped. Reproducing it (rather than inventing our own
    slug) is what lets us both verify the page we landed on and navigate there
    directly when the button is unclickable.
    """
    slug = (street or "").strip()
    slug = slug.replace("--", "-", 1)   # JS /--/ without /g: first match only
    slug = slug.replace("-", "~")
    slug = slug.replace(" ", "-")
    slug = slug.replace("'", "", 1)
    slug = slug.replace(",", "").replace(".", "")
    slug = slug.strip()

    city = (city or "").strip()
    state = (state or "").strip()
    if city:
        slug = f"{slug}/{city}"
    if state:
        slug = f"{slug}/{state}"

    slug = slug.replace(" ", "-").replace("--", "-", 1).replace("'", "", 1)
    slug = slug.replace(",", "", 1).replace(",", "-", 1).strip()
    return CYBER_ADDRESS_PREFIX + slug.lstrip("-").lower()


def cyber_address_url(street: str, city: str, state: str,
                      base: str = "https://www.cyberbackgroundchecks.com") -> str:
    """Absolute, *navigable* form of :func:`cyber_address_path`.

    Percent-encodes each path segment, which matters for one reason: an
    un-encoded "#" from a unit number ("624 W University Drive #260") makes the
    rest of the URL a fragment, so ``page.goto`` treats it as a same-document
    jump, aborts, and never issues a request. ``%23`` makes it a real
    navigation. (The site's own JS does *not* encode it — see
    :func:`strip_unit_designator` for the retry that handles what the site does.)
    """
    path = cyber_address_path(street, city, state)
    return base + "/".join(quote(part, safe="~") for part in path.split("/"))


def cyber_url_carries_query(url: str, street: str, city: str, state: str) -> bool:
    """True when *url* is the cyber address-results page for our address.

    Compared only up to a ``#``, after percent-decoding: the site's own handler
    drops the street into the URL verbatim, so a unit number like "#260" turns
    everything after it into a fragment and only the prefix reaches the server.
    Decoding first means our own ``%23`` navigation and the site's truncated one
    both compare equal to the address we asked for."""
    path = unquote(urlsplit(url or "").path).lower()
    want = cyber_address_path(street, city, state).split("#")[0].rstrip("-/")
    return bool(want) and path.startswith(want)


# ── fastpeoplesearch.com ────────────────────────────────────
# Its address form (GET /search?address1=…&address2=…) redirects to
# /address/<street-slug>_<city-slug>-<state-slug>, e.g. typing "3401 Oak Hill
# Drive" + "Granbury, TX" lands on /address/3401-oak-hill-drive_granbury-tx
# (verified live 2026-12-09). The slug keeps the street as typed.
FPS_ADDRESS_PREFIX = "/address/"


def fps_slug(text: str) -> str:
    """Pure: FastPeopleSearch-style slug — lowercase, runs of anything that is
    not a letter or digit become a single hyphen."""
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def fps_address_url(street: str, city: str, state: str,
                    base: str = "https://www.fastpeoplesearch.com") -> str:
    """The address-results URL, for the direct-navigation fallback."""
    loc = "-".join(p for p in (fps_slug(city), fps_slug(state)) if p)
    return f"{base}{FPS_ADDRESS_PREFIX}{fps_slug(street)}_{loc}"


# Street words the site may shorten or reorder in its URL. Compared in this
# short form on both sides.
_STREET_WORDS = {
    "street": "st", "drive": "dr", "road": "rd", "avenue": "ave", "av": "ave",
    "lane": "ln", "court": "ct", "boulevard": "blvd", "circle": "cir",
    "parkway": "pkwy", "place": "pl", "highway": "hwy", "terrace": "ter",
    "trail": "trl", "square": "sq", "north": "n", "south": "s", "east": "e",
    "west": "w", "northeast": "ne", "northwest": "nw", "southeast": "se",
    "southwest": "sw", "apartment": "apt", "suite": "ste",
}


def _street_tokens(text: str) -> set:
    return {_STREET_WORDS.get(t, t) for t in fps_slug(text).split("-") if t}


def fps_url_carries_query(url: str, street: str, city: str, state: str) -> bool:
    """True when *url* is the FastPeopleSearch results page for our address.

    The street is compared as a set of words (after shortening "Drive" → "dr"
    etc.), not as a prefix: the site rewrites some addresses — "810552 PO Box"
    comes back as /address/po-box-810552_dallas-texas (measured 2026-12-09), and
    a prefix test turned that correct results page into an INPUT_ERROR. The
    city must start the part after "_"; the state is not compared (the site may
    turn "Texas" into "tx")."""
    path = unquote(urlsplit(url or "").path).lower()
    if not path.startswith(FPS_ADDRESS_PREFIX):
        return False
    rest = path[len(FPS_ADDRESS_PREFIX):]
    street_part, _, loc_part = rest.partition("_")
    want, got = _street_tokens(street), _street_tokens(street_part)
    want_city = fps_slug(city)
    return bool(want) and want <= got and (not want_city or loc_part.startswith(want_city))


def strip_unit_designator(street: str) -> str:
    """Drop a trailing unit/suite/apartment designator from *street*.

    ``"624 W University Drive #260"`` -> ``"624 W University Drive"``. Returns
    the street unchanged when there's nothing to strip. Used only as a retry on
    cyberbackgroundchecks, whose URL scheme cannot represent a "#" unit at all —
    the building-level search is a real answer where the full street is
    guaranteed to fail."""
    stripped = _UNIT_PATTERN.sub("", (street or "").strip()).strip(" ,")
    return stripped or (street or "").strip()


def has_unit_designator(street: str) -> bool:
    """True when *street* carries a unit designator that could be stripped."""
    street = (street or "").strip()
    return bool(street) and strip_unit_designator(street) != street
