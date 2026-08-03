"""Tests for the pure parsing helpers in web_crawler.cyber_extractor.

The expected strings here are taken verbatim from a live profile page, whose
markup indents heavily inside headings and splits the address across two
<span class="d-block"> lines.
"""

from web_crawler.cyber_extractor import (
    _find_person, clean_text, parse_address_lines, split_city_state_zip, strip_age,
)


# ── clean_text ──────────────────────────────────────────────
def test_clean_text_collapses_the_sites_indentation():
    # What inner_text() actually returns for the name heading.
    raw = "Aaron Gutierrez\n                    \n\n                    "
    assert clean_text(raw) == "Aaron Gutierrez"


def test_clean_text_handles_none():
    assert clean_text(None) == ""


# ── strip_age ───────────────────────────────────────────────
def test_strip_age_removes_trailing_age():
    assert strip_age("Aaron Gutierrez Age: 28") == "Aaron Gutierrez"
    assert strip_age("Aaron Gutierrez\n\n  Age:\n 28") == "Aaron Gutierrez"


def test_strip_age_leaves_a_plain_name_alone():
    assert strip_age("Pascual C Gutierrez") == "Pascual C Gutierrez"


# ── split_city_state_zip ────────────────────────────────────
def test_split_city_state_zip_with_plus_four():
    # The site's second address line, including its +4 segment.
    assert split_city_state_zip("Mansfield, TX 76063 4618") == ("Mansfield", "TX", "76063")


def test_split_city_state_zip_without_zip():
    assert split_city_state_zip("Maypearl, TX") == ("Maypearl", "TX", "")


def test_split_city_state_zip_two_word_city():
    assert split_city_state_zip("Grand Prairie, TX 75050") == ("Grand Prairie", "TX", "75050")


def test_split_city_state_zip_rejects_a_street_line():
    assert split_city_state_zip("7793 Oak Dr") == ("", "", "")


# ── parse_address_lines ─────────────────────────────────────
def test_parse_address_lines_full():
    parsed = parse_address_lines(["7793 Oak Dr", "Mansfield, TX 76063 4618"])
    assert parsed["street"] == "7793 Oak Dr"
    assert parsed["city"] == "Mansfield"
    assert parsed["state"] == "TX"
    assert parsed["zip"] == "76063"
    assert parsed["full"] == "7793 Oak Dr, Mansfield, TX 76063 4618"


def test_parse_address_lines_street_only():
    parsed = parse_address_lines(["7793 Oak Dr"])
    assert parsed["street"] == "7793 Oak Dr"
    # No city is invented from a single line.
    assert (parsed["city"], parsed["state"], parsed["zip"]) == ("", "", "")


def test_parse_address_lines_ignores_blank_lines():
    parsed = parse_address_lines(["", "  ", "7793 Oak Dr", "Mansfield, TX 76063"])
    assert parsed["street"] == "7793 Oak Dr"
    assert parsed["city"] == "Mansfield"


def test_parse_address_lines_empty():
    assert parse_address_lines([])["street"] == ""


# ── _find_person (JSON-LD nested in @graph) ─────────────────
def test_find_person_inside_graph():
    # The shape this site uses for its other nodes — a flat top-level check
    # misses anything wrapped in @graph.
    doc = {"@context": "https://schema.org",
           "@graph": [{"@type": "Organization", "name": "CBC"},
                      {"@type": "Person", "name": "Aaron Gutierrez"}]}
    assert _find_person(doc)["name"] == "Aaron Gutierrez"


def test_find_person_handles_type_lists():
    doc = {"@graph": [{"@type": ["Thing", "Person"], "name": "Dana Miller"}]}
    assert _find_person(doc)["name"] == "Dana Miller"


def test_find_person_returns_none_for_this_sites_real_blocks():
    # What cyberbackgroundchecks actually ships: no Person anywhere.
    doc = {"@context": "https://schema.org", "@graph": [
        {"@type": "SiteNavigationElement", "name": "Name"},
        {"@type": "SiteNavigationElement", "name": "Address"}]}
    assert _find_person(doc) is None


def test_find_person_in_a_top_level_list():
    assert _find_person([{"@type": "WebSite"}, {"@type": "Person", "name": "X"}])["name"] == "X"
