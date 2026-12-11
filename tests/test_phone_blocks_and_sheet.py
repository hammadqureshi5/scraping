"""Phone blocks and the client's sheet layout.

The client fills their own input sheet by hand: PH NO holds one block per phone
(number / line type / carrier / "Last reported in …", blank line between),
Email is " | "-joined, and "not found" goes in PH NO when the site has nobody.
Checked against all 178 of their hand-filled phone cells (760 phones): parse +
rebuild reproduced every one. Numbers below are made up (555 exchange).
"""

import csv

import pytest

from web_crawler.records import format_phone_blocks, merge_phone_details, parse_phone_details
from web_crawler.storage import build_client_rows, export_xlsx

PAGE_TEXT = """John Q Example
Age 52 • Dallas, TX
Current Address
123 Example St, Dallas, TX 75201
Phone Numbers
(214) 555-0101
LandLine/Services
Level 3 Communications LLC
Last reported in November of 2026

(817) 555-0102
Wireless
T-Mobile USA Inc
Last reported in April of 2021

(972) 555-0103
Voip
Last reported in June of 2013
Email Addresses
john@example.com
"""

BLOCKS = """(214) 555-0101
LandLine/Services
Level 3 Communications LLC
Last reported in November of 2026

(817) 555-0102
Wireless
T-Mobile USA Inc
Last reported in April of 2021

(972) 555-0103
Voip
Last reported in June of 2013"""


# ── parse_phone_details ─────────────────────────────────────

def test_parses_the_phone_section_in_page_order():
    entries = parse_phone_details(PAGE_TEXT)
    assert [e["number"] for e in entries] == ["(214) 555-0101", "(817) 555-0102", "(972) 555-0103"]
    assert entries[0] == {"number": "(214) 555-0101", "type": "LandLine/Services",
                          "carrier": "Level 3 Communications LLC",
                          "last_reported": "Last reported in November of 2026"}


def test_carrier_may_be_missing():
    voip = parse_phone_details(PAGE_TEXT)[2]
    assert voip["type"] == "Voip" and voip["carrier"] == ""


def test_next_section_is_not_swallowed_as_a_carrier():
    text = "Phone Numbers\n(214) 555-0101\nWireless\nEmail Addresses\njohn@example.com\n"
    (entry,) = parse_phone_details(text)
    assert entry["carrier"] == ""


def test_stops_at_an_unrelated_line_after_a_complete_block():
    text = ("Phone Numbers\n(214) 555-0101\nWireless\nT-Mobile USA Inc\n"
            "Last reported in April of 2021\nPossible Relatives\nJane Example\n")
    assert len(parse_phone_details(text)) == 1


def test_duplicate_numbers_kept_once():
    text = "Phone Numbers\n(214) 555-0101\nWireless\n(214) 555-0101\nWireless\n"
    assert len(parse_phone_details(text)) == 1


def test_type_on_the_same_line_as_the_number():
    (entry,) = parse_phone_details("(214) 555-0101 - Wireless\nT-Mobile USA Inc\n")
    assert entry["type"] == "Wireless" and entry["carrier"] == "T-Mobile USA Inc"


def test_leading_quote_from_a_paste_is_tolerated():
    (entry,) = parse_phone_details('"(718) 555-0109\nWireless\nT-Mobile USA Inc\n')
    assert entry["number"] == "(718) 555-0109"


def test_no_phones_gives_nothing():
    assert parse_phone_details("Phone Numbers\nNo phone numbers on file\n") == []
    assert parse_phone_details("") == []
    assert parse_phone_details(None) == []


# ── the LIVE TPS layout (Dec 2026) ──────────────────────────
# Captured from a real profile page: type on the number's line, the date BEFORE
# the carrier, short carrier names, "Possible Primary Phone" on the first. The
# old parser treated the date as a block's end, so it kept only the first phone.

LIVE_TEXT = """Moises Example
Age 37, Born June 1989
(817) 555-0168
Current Address
1 Example St
Phone Numbers
Includes the current and past phone numbers for Moises Example.
(817) 555-0168 - Wireless
Possible Primary Phone
Last reported Nov 2026
AT&T
(817) 555-0156 - Landline
Last reported Jul 2021
AT&T

(586) 555-0185 - Wireless
Last reported Mar 2026
T-Mobile
Full Background Report  Sponsored Link
Arrest Records
Email Addresses
someone@example.com
"""


def test_live_layout_parses_every_phone():
    entries = parse_phone_details(LIVE_TEXT)
    assert [e["number"] for e in entries] == ["(817) 555-0168", "(817) 555-0156", "(586) 555-0185"]


def test_live_layout_written_in_the_client_format():
    assert format_phone_blocks(parse_phone_details(LIVE_TEXT)) == (
        "(817) 555-0168\nWireless\nAT&T\nLast reported in November of 2026\n\n"
        "(817) 555-0156\nLandLine/Services\nAT&T\nLast reported in July of 2021\n\n"
        "(586) 555-0185\nWireless\nT-Mobile\nLast reported in March of 2026")


def test_live_layout_stops_before_the_ad_block():
    last = parse_phone_details(LIVE_TEXT)[-1]
    assert last["carrier"] == "T-Mobile"   # not "Full Background Report…"


def test_summary_number_above_the_section_is_not_counted_twice():
    assert len(parse_phone_details(LIVE_TEXT)) == 3


@pytest.mark.parametrize("raw,expected", [
    ("Last reported Nov 2026", "Last reported in November of 2026"),
    ("Last reported Sep. 2019", "Last reported in September of 2019"),
    ("Last reported in March of 2016", "Last reported in March of 2016"),   # already client format
    ("Last reported recently", "Last reported recently"),                 # unknown: kept
])
def test_normalize_last_reported(raw, expected):
    from web_crawler.records import normalize_last_reported
    assert normalize_last_reported(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("Landline", "LandLine/Services"),       # live site -> client's sheet
    ("LandLine/Services", "LandLine/Services"),
    ("wireless", "Wireless"),
    ("VoIP", "Voip"),
    ("Pager", "Pager"),
    ("Satellite", "Satellite"),              # unknown: kept as the site words it
])
def test_phone_type_in_the_client_wording(raw, expected):
    from web_crawler.records import normalize_phone_type
    assert normalize_phone_type(raw) == expected


def test_saved_live_style_blocks_are_rewritten_for_the_sheet():
    # A row saved before the wording/date normalisation existed.
    old = "(817) 555-0156\nLandline\nLast reported Jul 2021\nAT&T\n\n(214) 555-0101"
    _, rows, _ = build_client_rows(INPUT, [{"Input Row #": "2", "Status": "SUCCESS",
                                            "Phone Numbers": old}])
    assert rows[0][9] == ("(817) 555-0156\nLandLine/Services\nAT&T\n"
                          "Last reported in July of 2021\n\n(214) 555-0101")


# ── format / merge ──────────────────────────────────────────

def test_round_trip_reproduces_the_client_format():
    assert format_phone_blocks(parse_phone_details(PAGE_TEXT)) == BLOCKS


def test_bare_numbers_format_one_per_block():
    assert format_phone_blocks(["(214) 555-0101", "(817) 555-0102"]) == \
        "(214) 555-0101\n\n(817) 555-0102"


def test_merge_keeps_numbers_the_text_parse_missed():
    details = parse_phone_details(PAGE_TEXT)
    merged = merge_phone_details(["214-555-0101", "(469) 555-0199"], details)
    assert [e["number"] for e in merged][-1] == "(469) 555-0199"
    assert len(merged) == 4   # 214-555-0101 is the same as (214) 555-0101


def test_merge_with_no_details_uses_the_numbers():
    merged = merge_phone_details(["(214) 555-0101"], [])
    assert format_phone_blocks(merged) == "(214) 555-0101"


# ── build_client_rows: the client's sheet ───────────────────

INPUT = [
    ["Name", "Addresse", "City", "State", "Zip Code", "Mailling Addresse", "Mail City",
     "State", "Zip Code", "PH NO", "Email", "Agent Name", "Agent Address"],
    ["John Example", "1 A St", "Dallas", "Tx", "75201", "1 A St", "Dallas", "Texas", "75201",
     "", "", "", ""],
    ["Nobody Here", "2 B St", "Dallas", "Tx", "75201", "", "", "", "", "", "", "", ""],
    ["Hand Filled", "3 C St", "Plano", "Tx", "75074", "", "", "", "", "(214) 555-0177\nWireless",
     "kept@example.com", "", ""],
    ["Maybe Wrong", "4 D St", "Plano", "Tx", "75074", "", "", "", "", "", "", "", ""],
]
RESULTS = [
    {"Input Row #": "2", "Status": "SUCCESS", "Phone Numbers": BLOCKS,
     "Emails": "john@example.com | jq@example.com", "Agent Name": "John Q Example",
     "Agent Address": "123 Example St, Dallas, TX, 75201"},
    {"Input Row #": "3", "Status": "NOT_FOUND"},
    {"Input Row #": "4", "Status": "FAILED"},
    {"Input Row #": "5", "Status": "LOW_CONFIDENCE",
     "Phone Numbers": "(214) 555-0150 | (214) 555-0151", "Emails": ""},
]


def test_sheet_keeps_the_input_header_and_order():
    header, rows, _ = build_client_rows(INPUT, RESULTS)
    assert header == INPUT[0]
    assert [r[0] for r in rows] == ["John Example", "Nobody Here", "Hand Filled", "Maybe Wrong"]


def test_success_fills_phone_blocks_and_emails():
    _, rows, statuses = build_client_rows(INPUT, RESULTS)
    assert rows[0][9] == BLOCKS
    assert rows[0][10] == "john@example.com\njq@example.com"   # one per line
    assert rows[0][11] == "John Q Example"
    assert statuses[0] == "SUCCESS"


def test_not_found_says_not_found():
    _, rows, _ = build_client_rows(INPUT, RESULTS)
    assert rows[1][9] == "not found"


def test_failed_row_keeps_what_the_input_had():
    _, rows, statuses = build_client_rows(INPUT, RESULTS)
    assert rows[2][9] == "(214) 555-0177\nWireless"
    assert rows[2][10] == "kept@example.com"
    assert statuses[2] == ""


def test_old_pipe_results_shown_as_blocks():
    _, rows, statuses = build_client_rows(INPUT, RESULTS)
    assert rows[3][9] == "(214) 555-0150\n\n(214) 555-0151"
    assert statuses[3] == "LOW_CONFIDENCE"


def test_result_for_a_different_name_is_not_written_into_the_row():
    # input.csv edited after the scrape: row 2 is now someone else.
    moved = [{"Input Row #": "2", "Status": "SUCCESS", "Target Name": "Somebody Else",
              "Phone Numbers": "(214) 555-0101", "Emails": "x@example.com"}]
    _, rows, statuses = build_client_rows(INPUT, moved)
    assert rows[0][9] == "" and statuses[0] == ""


def test_name_match_ignores_case_and_spacing():
    rec = [{"Input Row #": "2", "Status": "NOT_FOUND", "Target Name": "  john   EXAMPLE "}]
    _, rows, _ = build_client_rows(INPUT, rec)
    assert rows[0][9] == "not found"


def test_missing_contact_columns_are_appended():
    header, rows, _ = build_client_rows([["Name", "Addresse"], ["John", "1 A St"]],
                                        [{"Input Row #": "2", "Status": "SUCCESS",
                                          "Phone Numbers": "(214) 555-0101", "Emails": "j@x.com"}])
    assert header == ["Name", "Addresse", "PH NO", "Email", "Agent Name", "Agent Address"]
    assert rows[0][2:4] == ["(214) 555-0101", "j@x.com"]


def test_row_numbers_match_read_input_csv_with_blank_rows(tmp_path):
    # read_input_csv numbers rows by position and skips blank lines without
    # renumbering; the sheet must line up with that exactly.
    from web_crawler.storage import read_input_csv
    path = tmp_path / "in.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerows([INPUT[0], INPUT[1], [""] * 13, INPUT[2]])
    nums = [r["Input Row #"] for r in read_input_csv(str(path))]
    with open(path, newline="", encoding="utf-8") as f:
        _, rows, _ = build_client_rows(list(csv.reader(f)),
                                       [{"Input Row #": str(nums[1]), "Status": "NOT_FOUND"}])
    assert rows[2][0] == "Nobody Here" and rows[2][9] == "not found"


# ── export_xlsx with the input file ─────────────────────────

openpyxl = pytest.importorskip("openpyxl")


def test_export_puts_the_client_sheet_first(tmp_path):
    from web_crawler.records import OUTPUT_FIELDNAMES
    in_path, res_path, xlsx = tmp_path / "input.csv", tmp_path / "results.csv", tmp_path / "r.xlsx"
    with open(in_path, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(INPUT)
    with open(res_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=OUTPUT_FIELDNAMES, extrasaction="ignore")
        w.writeheader()
        w.writerows(RESULTS)
    assert export_xlsx(str(res_path), str(xlsx), input_csv=str(in_path)) is True
    wb = openpyxl.load_workbook(xlsx)
    assert wb.sheetnames[:2] == ["Results", "Run details"]
    ws = wb["Results"]
    assert [c.value for c in ws[1]] == INPUT[0]
    assert ws.cell(row=2, column=10).value == BLOCKS
    assert ws.cell(row=2, column=10).alignment.wrap_text is True
    assert ws.cell(row=3, column=10).value == "not found"
    assert ws.cell(row=1, column=10).fill.fgColor.rgb.endswith("00FFFF")   # cyan header
    assert ws.cell(row=1, column=10).font.bold is True
    assert [c.value for c in wb["Run details"][1]] == OUTPUT_FIELDNAMES
