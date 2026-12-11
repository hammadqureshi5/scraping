"""A profile read must carry contact data; FPS emails come from the page's
email section; the client sheet lists one email per line; the check-page hint
names the right site."""
from web_crawler.browser_search import site_check_hint
from web_crawler.fps_extractor import fps_person_record, merge_emails, parse_email_section
from web_crawler.fps_search import debug_file_stem
from web_crawler.records import has_contact_data
from web_crawler.storage import as_email_lines


def test_name_only_record_has_no_contact_data():
    assert not has_contact_data({"Agent Name": "Alex Gonzalez", "Phone Numbers": "",
                                 "Emails": "", "Agent Address": "", "Mailing Address": ""})
    assert not has_contact_data({"Agent Name": "Alex Gonzalez", "Emails": "  "})


def test_any_phone_email_or_address_counts():
    assert has_contact_data({"Phone Numbers": "(214) 555-0101"})
    assert has_contact_data({"Emails": "a@b.com"})
    assert has_contact_data({"Agent Address": "1 Main St, Dallas, TX"})
    assert has_contact_data({"Mailing Address": "1 Main St"})


def test_email_section_found_after_an_earlier_mention():
    text = ("Jump to\nPhone Numbers\nEmail Addresses\nAddress History\n"
            "...\nEmail Addresses\nfor Jane Doe in Granbury, TX\n"
            "jane@example.com\njd@example.org\nAlso Known As\nJane D")
    assert parse_email_section(text) == ["jane@example.com", "jd@example.org"]


def test_email_section_stops_at_next_heading():
    text = "Email Addresses\nfor Jane\na@x.com\nAlso Known As\nb@y.com"
    assert parse_email_section(text) == ["a@x.com"]


def test_merge_emails_dedupes_and_drops_junk():
    assert merge_emails(["A@x.com", "not an email", ""], ["a@x.com", "b@y.com"]) == \
        ["A@x.com", "b@y.com"]


def test_dom_emails_used_when_text_has_none():
    rec = fps_person_record([], "Jane Doe\n(no email text)", "Jane Doe",
                            dom_emails=["jane@example.com", "jd@example.org"])
    assert rec["Emails"] == "jane@example.com | jd@example.org"


def test_client_sheet_email_lines():
    assert as_email_lines("a@x.com | b@y.com |  c@z.com") == "a@x.com\nb@y.com\nc@z.com"
    assert as_email_lines("a@x.com\r\nb@y.com") == "a@x.com\nb@y.com"
    assert as_email_lines("") == ""
    assert as_email_lines(None) == ""


def test_site_check_hint_names_the_site():
    assert "FastPeopleSearch" in site_check_hint("fastpeoplesearch")
    assert "FastPeopleSearch" in site_check_hint("fps")
    assert "TruePeopleSearch" in site_check_hint("truepeoplesearch")


def test_debug_file_stem_is_safe():
    stem = debug_file_stem("row 9/50 (CSV #10) Alex Gonzalez", when=0)
    assert "/" not in stem and "#" not in stem and " " not in stem
    assert stem.endswith("row_9_50_CSV_10_Alex_Gonzalez")
