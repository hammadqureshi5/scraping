"""Cyber profile phones in the client's block format; emails from the plain
"Email Addresses" block (live markup, 2026-12-11)."""
from web_crawler.cyber_extractor import cyber_emails, cyber_phone_entries
from web_crawler.records import format_phone_blocks


def test_phone_details_become_client_blocks():
    raw = [
        {"number": "(254) 396-7944", "type": "Wireless",
         "carrier": "New Cingular Wireless PCS LLC - IL",
         "last_reported": "Last reported in November of 2026"},
        {"number": "(254) 835-5155", "type": "LandLine/Services",
         "carrier": "Windstream Sugar Land LLC",
         "last_reported": "Last reported in February of 2005"},
    ]
    assert format_phone_blocks(cyber_phone_entries(raw)) == (
        "(254) 396-7944\nWireless\nNew Cingular Wireless PCS LLC - IL\n"
        "Last reported in November of 2026\n\n"
        "(254) 835-5155\nLandLine/Services\nWindstream Sugar Land LLC\n"
        "Last reported in February of 2005")


def test_title_fills_missing_type_and_carrier():
    raw = [{"number": "(469) 216-7100", "title":
            "Find other people associated with (469) 216-7100 "
            "(Wireless - New Cingular Wireless PCS LLC - IL)"}]
    assert cyber_phone_entries(raw) == [{"number": "(469) 216-7100", "type": "Wireless",
                                         "carrier": "New Cingular Wireless PCS LLC - IL"}]


def test_short_wording_is_normalised_and_duplicates_dropped():
    raw = [{"number": "(817) 924-2856", "type": "Landline",
            "last_reported": "Last reported Jul 2021"},
           {"number": "817-924-2856"}, "(817) 555-0101"]
    entries = cyber_phone_entries(raw)
    assert entries[0] == {"number": "(817) 924-2856", "type": "LandLine/Services",
                          "last_reported": "Last reported in July of 2021"}
    assert [e["number"] for e in entries] == ["(817) 924-2856", "(817) 555-0101"]


def test_emails_from_the_plain_block():
    block = ("Email Addresses\nrebelbychoice58@gmail.com | darlasheppard@yahoo.com | "
             "DarlaSheppard@yahoo.com | darla@equibrand.com")
    assert cyber_emails(["", block]) == ["rebelbychoice58@gmail.com",
                                         "darlasheppard@yahoo.com", "darla@equibrand.com"]


def test_no_email_block_gives_nothing():
    assert cyber_emails(["Email Addresses\nNone found"]) == []
    assert cyber_emails(None) == []


def test_long_email_lists_are_not_cut():
    block = "Email Addresses\n" + " | ".join(f"person{i}@example.com" for i in range(45))
    assert len(cyber_emails([block])) == 45
