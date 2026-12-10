"""FastPeopleSearch (--source fps): URL helpers, profile extraction, wiring.

Shapes are from the live site (2026-12-09); names, numbers and emails below are
made up. The live profile's phone section is already in the client's format —
full legal carrier names — plus a "First Reported" line per phone.
"""

import json

import pytest

from web_crawler.form_input import fps_address_url, fps_slug, fps_url_carries_query
from web_crawler.fps_extractor import fps_person_record, parse_email_section
from web_crawler.records import format_phone_blocks, parse_phone_details

PROFILE_TEXT = """Names / D / Doe / Jane Doe / TX / Granbury
Jane Doe
in Granbury, TX (Texas)
Age 45, Born January 1981
Lives in Granbury, TX
Current Cell: (817) 555-0101
Full Background Report  (Sponsored)
Current Address (Since March 2018)
1 Example Dr
Granbury TX 76048
Phone Numbers
for Jane Doe in Granbury, TX
(817) 555-0101 (Current Cell)
Wireless
Last Reported Nov 2026
First Reported Nov 2022
New Cingular Wireless PCS LLC - GA
(817) 555-0102
Landline
Last Reported Apr 2021
First Reported Apr 2021
Southwestern Bell Telephone Company
Full Background Report  (Sponsored)
Arrest Records
Email Addresses
for Jane Doe in Granbury, TX
jane.doe@example.com
jdoe@example.net
Also Known As
Jane S Doe
"""

PERSON = {
    "@context": "https://schema.org", "@type": "Person",
    "name": "Jane Shauntya Doe", "givenName": "Jane", "familyName": "Doe",
    "homeLocation": {"@type": "Place", "address": {
        "@type": "PostalAddress", "streetAddress": "1 Example Dr",
        "addressLocality": "Granbury", "addressRegion": "TX", "postalCode": "76048"}},
    "telephone": ["(817) 555-0101", "(817) 555-0102", "(817) 555-0199"],
}
JSONLD = [json.dumps({"@type": "Organization", "name": "FastPeopleSearch"}), json.dumps(PERSON)]

CLIENT_BLOCKS = (
    "(817) 555-0101\nWireless\nNew Cingular Wireless PCS LLC - GA\nLast reported in November of 2026\n\n"
    "(817) 555-0102\nLandLine/Services\nSouthwestern Bell Telephone Company\n"
    "Last reported in April of 2021\n\n"
    "(817) 555-0199")


# ── URL helpers ─────────────────────────────────────────────

def test_slug():
    assert fps_slug("3401 Oak Hill Drive") == "3401-oak-hill-drive"
    assert fps_slug("Granbury, TX") == "granbury-tx"
    assert fps_slug("  St. Mary's  Rd #2 ") == "st-mary-s-rd-2"


def test_address_url_matches_the_live_redirect():
    assert fps_address_url("3401 Oak Hill Drive", "Granbury", "TX") == \
        "https://www.fastpeoplesearch.com/address/3401-oak-hill-drive_granbury-tx"


@pytest.mark.parametrize("url,ok", [
    ("https://www.fastpeoplesearch.com/address/3401-oak-hill-drive_granbury-tx", True),
    ("https://www.fastpeoplesearch.com/address/3401-oak-hill-drive_granbury-texas", True),
    ("https://www.fastpeoplesearch.com/address/3401-oak-hill-drive_granbury-tx-76048", True),
    ("https://www.fastpeoplesearch.com/address/9-other-st_granbury-tx", False),
    ("https://www.fastpeoplesearch.com/address/3401-oak-hill-drive_dallas-tx", False),
    ("https://www.fastpeoplesearch.com/", False),
    ("https://www.fastpeoplesearch.com/rate-limited", False),
])
def test_url_carries_query(url, ok):
    assert fps_url_carries_query(url, "3401 Oak Hill Drive", "Granbury", "Texas") is ok


def test_po_box_rewritten_by_the_site_still_counts_as_our_search():
    # Typed "810552 PO Box"; the site answered /address/po-box-810552_dallas-texas.
    url = "https://www.fastpeoplesearch.com/address/po-box-810552_dallas-texas"
    assert fps_url_carries_query(url, "810552 PO Box", "Dallas", "Texas")


def test_shortened_street_words_still_match():
    url = "https://www.fastpeoplesearch.com/address/3401-oak-hill-dr_granbury-tx-76048"
    assert fps_url_carries_query(url, "3401 Oak Hill Drive", "Granbury", "TX")


def test_a_different_house_number_does_not_match():
    url = "https://www.fastpeoplesearch.com/address/3402-oak-hill-dr_granbury-tx"
    assert not fps_url_carries_query(url, "3401 Oak Hill Drive", "Granbury", "TX")


def test_bot_check_page_is_a_challenge():
    from web_crawler.challenge import CHALLENGE, classify_page, has_solvable_widget, is_site_check
    url = ("https://www.fastpeoplesearch.com/bot-check?redirect=https%3A%2F%2Fwww."
           "fastpeoplesearch.com%2Faddress%2F3401-oak-hill-drive_granbury-texas")
    assert is_site_check(url=url)
    assert classify_page(title="FastPeopleSearch", url=url) == CHALLENGE


# ── phones: "First Reported" must not become the carrier ────

def test_first_reported_line_is_skipped():
    entries = parse_phone_details(PROFILE_TEXT)
    assert entries[0]["carrier"] == "New Cingular Wireless PCS LLC - GA"
    assert entries[1]["carrier"] == "Southwestern Bell Telephone Company"
    assert len(entries) == 2


def test_current_cell_suffix_does_not_break_the_number():
    assert parse_phone_details(PROFILE_TEXT)[0]["number"] == "(817) 555-0101"


# ── emails ──────────────────────────────────────────────────

def test_email_section_until_the_next_heading():
    assert parse_email_section(PROFILE_TEXT) == ["jane.doe@example.com", "jdoe@example.net"]


def test_no_email_section():
    assert parse_email_section("Phone Numbers\n(817) 555-0101\n") == []


def test_site_email_is_dropped():
    text = "Email Addresses\nsupport@truepeoplesearch.com\nreal@example.com\nAlso Known As\n"
    assert parse_email_section(text) == ["real@example.com"]


# ── the whole record ────────────────────────────────────────

def test_record_from_jsonld_and_text():
    rec = fps_person_record(JSONLD, PROFILE_TEXT)
    assert rec["Agent Name"] == "Jane Shauntya Doe"
    assert rec["Agent Address"] == "1 Example Dr, Granbury, TX, 76048"
    assert (rec["Mailing City"], rec["Mailing State"], rec["Mailing Zip"]) == ("Granbury", "TX", "76048")
    assert rec["Emails"] == "jane.doe@example.com | jdoe@example.net"
    # Client's format, and the JSON-LD number the text didn't detail is kept.
    assert rec["Phone Numbers"] == CLIENT_BLOCKS


def test_record_without_jsonld_uses_the_heading_and_text():
    rec = fps_person_record([], PROFILE_TEXT, h1="Jane Doe\nin Granbury, TX (Texas)")
    assert rec["Agent Name"] == "Jane Doe"
    assert rec["Phone Numbers"].startswith("(817) 555-0101\nWireless")


def test_page_with_no_person_gives_none():
    assert fps_person_record([json.dumps({"@type": "Organization"})], "Nothing here") is None


def test_person_inside_a_graph_is_found():
    graph = json.dumps({"@graph": [{"@type": "WebPage"}, PERSON]})
    assert fps_person_record([graph], "")["Agent Name"] == "Jane Shauntya Doe"


# ── wiring ──────────────────────────────────────────────────

def test_cli_accepts_fps():
    from web_crawler.cli import parse_args
    assert parse_args(["--source", "fps"]).source == "fps"


def test_cli_picks_the_fps_module_and_host():
    from web_crawler import cli, fps_search
    assert cli._get_search_module("fps") is fps_search
    assert cli._target_host("fps") == "fastpeoplesearch"
    assert "fps" in cli.PAUSING_SOURCES


def test_fps_module_offers_what_the_run_loop_calls():
    from web_crawler import fps_search
    assert callable(fps_search.search_property)
    assert callable(fps_search.log_public_ip)


def test_no_results_markers_ignore_real_counts():
    from web_crawler.fps_search import NO_RESULTS_MARKERS
    from web_crawler.records import has_no_results_marker
    assert not has_no_results_marker(
        "33 FREE public property records found associated with this address.", NO_RESULTS_MARKERS)
    assert not has_no_results_marker("10 FREE public property records found", NO_RESULTS_MARKERS)
    assert has_no_results_marker("0 FREE public property records found", NO_RESULTS_MARKERS)


def test_rate_limit_message_names_the_site():
    from web_crawler.cli import rate_limit_guidance
    assert rate_limit_guidance(None, site="FastPeopleSearch").startswith("FastPeopleSearch")


def test_round_trip_of_the_client_format_still_holds():
    # The client's own cells must survive parse + rebuild unchanged.
    assert format_phone_blocks(parse_phone_details(CLIENT_BLOCKS)) == CLIENT_BLOCKS
