"""Unit tests for web_crawler.form_input — the pure side of filling and
verifying the sites' address forms.

The URL builders here are not guesses: they reproduce the transforms in each
site's own submit JS (captured with tools/dump_search_form.py), which is what
makes them usable both as a fallback navigation and as proof that the results
page we landed on really searched the row's address.
"""

from web_crawler.form_input import (
    address_fields_landed, check_fields_landed, city_state_query,
    cyber_address_path, cyber_address_url, cyber_url_carries_query,
    has_unit_designator, normalize_value, strip_unit_designator,
    tps_address_url, tps_url_carries_query,
)


# ── city_state_query ────────────────────────────────────────
def test_city_state_query_joins_with_comma():
    # The comma is required: cyber's search() splits this field on it.
    assert city_state_query("Mansfield", "Texas") == "Mansfield, Texas"


def test_city_state_query_trims_and_strips_stray_commas():
    assert city_state_query("  Venus , ", " Texas ") == "Venus, Texas"


def test_city_state_query_single_value_has_no_dangling_comma():
    assert city_state_query("Denton", "") == "Denton"
    assert city_state_query("", "Texas") == "Texas"
    assert city_state_query("", "") == ""


# ── normalize_value ─────────────────────────────────────────
def test_normalize_value_collapses_whitespace_and_case():
    assert normalize_value("  624  W University   Dr ") == "624 w university dr"
    assert normalize_value(None) == ""


# ── check_fields_landed ─────────────────────────────────────
def test_check_fields_landed_all_good():
    assert check_fields_landed(
        {"Street Address": "123 Main St", "City/State": "Austin, TX"},
        {"Street Address": "123 Main St", "City/State": "Austin, TX"}) == []


def test_check_fields_landed_allows_typeahead_expansion():
    # The site's autocomplete may append to what we typed; still our value.
    assert check_fields_landed(
        {"City/State": "Austin, TX"},
        {"City/State": "Austin, TX, USA"}) == []


def test_check_fields_landed_reports_empty_field():
    problems = check_fields_landed(
        {"Street Address": "123 Main St"}, {"Street Address": ""})
    assert len(problems) == 1
    assert "field is empty" in problems[0]
    assert "123 Main St" in problems[0]


def test_check_fields_landed_reports_wrong_content():
    # The real bug: the city landed in the box, the street did not.
    problems = check_fields_landed(
        {"Street Address": "123 Main St"}, {"Street Address": "Austin, TX"})
    assert len(problems) == 1
    assert "Austin, TX" in problems[0] and "123 Main St" in problems[0]


def test_check_fields_landed_reports_blank_input_data():
    problems = check_fields_landed({"City/State": ""}, {"City/State": ""})
    assert len(problems) == 1
    assert "blank" in problems[0]


def test_check_fields_landed_lists_every_bad_field():
    problems = check_fields_landed(
        {"Street Address": "123 Main St", "City/State": "Austin, TX"},
        {"Street Address": "", "City/State": ""})
    assert len(problems) == 2


# ── address_fields_landed ───────────────────────────────────
def test_address_fields_landed_ok():
    assert address_fields_landed("123 Main St", "Austin", "TX",
                                 street_val="123 Main St",
                                 city_val="Austin, TX") is True


def test_address_fields_landed_requires_city_and_state_in_input():
    assert address_fields_landed("123 Main St", "Austin", "",
                                 street_val="123 Main St",
                                 city_val="Austin") is False


# ── truepeoplesearch URLs ───────────────────────────────────
def test_tps_address_url_matches_the_sites_own_submit():
    url = tps_address_url("7793 Oak Drive", "Mansfield", "Texas")
    assert url == ("https://www.truepeoplesearch.com/resultaddress"
                   "?streetaddress=7793+Oak+Drive&citystatezip=Mansfield%2C+Texas")


def test_tps_url_carries_query_accepts_extra_params():
    url = ("https://www.truepeoplesearch.com/resultaddress?streetaddress=7793+Oak+Drive"
           "&citystatezip=Mansfield%2C+Texas&rid=abc123")
    assert tps_url_carries_query(url, "7793 Oak Drive", "Mansfield", "Texas") is True


def test_tps_url_carries_query_rejects_empty_form_submit():
    # What an unfilled form produces — must not be mistaken for a real search.
    url = "https://www.truepeoplesearch.com/resultaddress?streetaddress=&citystatezip="
    assert tps_url_carries_query(url, "7793 Oak Drive", "Mansfield", "Texas") is False


def test_tps_url_carries_query_rejects_a_name_search():
    # The Name panel's button submits /results?name=… — a different search.
    url = "https://www.truepeoplesearch.com/results?name=&citystatezip=Mansfield%2C+Texas"
    assert tps_url_carries_query(url, "7793 Oak Drive", "Mansfield", "Texas") is False


def test_tps_url_carries_query_rejects_a_different_address():
    url = ("https://www.truepeoplesearch.com/resultaddress?streetaddress=1+Other+Rd"
           "&citystatezip=Mansfield%2C+Texas")
    assert tps_url_carries_query(url, "7793 Oak Drive", "Mansfield", "Texas") is False


# ── cyberbackgroundchecks URLs ──────────────────────────────
def test_cyber_address_path_mirrors_the_sites_slug():
    assert cyber_address_path("7793 Oak Drive", "Mansfield", "Texas") == \
        "/address/7793-oak-drive/mansfield/texas"


def test_cyber_address_path_strips_punctuation_like_the_site_does():
    assert cyber_address_path("413 Gib Woodall Dr., Apt 2", "Venus", "Texas") == \
        "/address/413-gib-woodall-dr-apt-2/venus/texas"


def test_cyber_address_path_turns_hyphens_into_tildes():
    # The site's own transform: the first "--" collapses, then '-' -> '~'.
    assert cyber_address_path("100 Farm-To-Market 157", "Venus", "Texas") == \
        "/address/100-farm~to~market-157/venus/texas"


def test_cyber_address_url_is_absolute():
    assert cyber_address_url("7793 Oak Drive", "Mansfield", "Texas") == \
        "https://www.cyberbackgroundchecks.com/address/7793-oak-drive/mansfield/texas"


def test_cyber_url_carries_query_true_on_the_results_page():
    assert cyber_url_carries_query(
        "https://www.cyberbackgroundchecks.com/address/7793-oak-drive/mansfield/texas",
        "7793 Oak Drive", "Mansfield", "Texas") is True


def test_cyber_url_carries_query_false_on_the_homepage():
    # A click that never navigated leaves us on /address — not results.
    assert cyber_url_carries_query("https://www.cyberbackgroundchecks.com/address",
                                   "7793 Oak Drive", "Mansfield", "Texas") is False


def test_cyber_url_carries_query_false_for_a_different_address():
    assert cyber_url_carries_query(
        "https://www.cyberbackgroundchecks.com/address/1-other-rd/mansfield/texas",
        "7793 Oak Drive", "Mansfield", "Texas") is False


def test_cyber_url_carries_query_handles_unit_numbers_truncated_by_the_site():
    # "#260" makes everything after it a URL fragment — the site's behaviour, so
    # only the part that actually reached the server is compared.
    assert cyber_url_carries_query(
        "https://www.cyberbackgroundchecks.com/address/624-w-university-drive-",
        "624 W University Drive #260", "Denton", "Texas") is True


# ── unit designators (cyber cannot represent them in its URL) ────
def test_strip_unit_designator_hash_number():
    assert strip_unit_designator("624 W University Drive #260") == "624 W University Drive"


def test_strip_unit_designator_apt_and_suite_words():
    assert strip_unit_designator("413 Gib Woodall Dr Apt 2") == "413 Gib Woodall Dr"
    assert strip_unit_designator("100 Main St, Suite 300") == "100 Main St"
    assert strip_unit_designator("55 Oak Blvd Ste. 4B") == "55 Oak Blvd"
    assert strip_unit_designator("7 Elm Ct Unit 12") == "7 Elm Ct"


def test_strip_unit_designator_leaves_plain_streets_alone():
    assert strip_unit_designator("7793 Oak Drive") == "7793 Oak Drive"
    # A house number is not a unit — must never be stripped.
    assert strip_unit_designator("360 N Armstrong Road") == "360 N Armstrong Road"


def test_strip_unit_designator_never_returns_empty():
    assert strip_unit_designator("#260") == "#260"
    assert strip_unit_designator("") == ""


def test_has_unit_designator():
    assert has_unit_designator("624 W University Drive #260") is True
    assert has_unit_designator("7793 Oak Drive") is False
    assert has_unit_designator("") is False


def test_cyber_address_url_encodes_a_unit_hash():
    # Unencoded, the "#" makes the rest a fragment and page.goto never navigates.
    url = cyber_address_url("624 W University Drive #260", "Denton", "Texas")
    assert "%23260" in url
    assert "#" not in url


def test_cyber_url_carries_query_matches_our_encoded_navigation():
    assert cyber_url_carries_query(
        "https://www.cyberbackgroundchecks.com/address/624-w-university-drive-%23260/denton/texas",
        "624 W University Drive #260", "Denton", "Texas") is True


def test_cyber_url_carries_query_matches_building_level_retry():
    assert cyber_url_carries_query(
        "https://www.cyberbackgroundchecks.com/address/624-w-university-drive/denton/texas",
        "624 W University Drive", "Denton", "Texas") is True
