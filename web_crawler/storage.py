# ============================================================
# storage.py — Input CSV reading, results CSV I/O, xlsx export
# ============================================================
"""All disk I/O for the scraper.

- Input is read with a *positional* reader (not csv.DictReader) because real
  input files have blank/duplicated headers that DictReader silently merges.
- Each successful row is appended to results.csv immediately so a crash/stop
  loses nothing — this same file is what auto-resume reads.
- results.xlsx is a derived, formatted export of results.csv (the CSV stays the
  crash-safe source of truth).
"""

import contextlib
import csv
import datetime
import logging
import os
import re
import time

try:  # Windows (the supported platform)
    import msvcrt
    fcntl = None
except ImportError:  # pragma: no cover
    msvcrt = None
    import fcntl

from web_crawler.records import OUTPUT_FIELDNAMES, STATUS_SUCCESS

logger = logging.getLogger(__name__)


# ── Input CSV ───────────────────────────────────────────────
def _find_column(header: list, must_contain: str, prefer: str = None,
                 avoid: str = None, default: int = None, after: int = None):
    """Return the index of the best-matching header column.

    Matches columns whose (lowercased) name contains ``must_contain``. When
    several match, a column also containing ``prefer`` wins (e.g. prefer
    'property' over 'mailing'); columns containing ``avoid`` are dropped from
    the pool. ``after`` keeps only columns positioned strictly after that index
    — used to locate the mailing block's City/State by position when their
    headers are misspelled (e.g. 'Maul City') and can't be matched by name.
    Falls back to ``default`` if nothing matches.

    Positional parsing is used (not csv.DictReader) because the real input file
    has blank, duplicated headers — the target-name column has an empty header —
    which DictReader would silently merge and drop."""
    candidates = [i for i, c in enumerate(header) if must_contain in c.lower()]
    if avoid:
        candidates = [i for i in candidates if avoid not in header[i].lower()]
    if after is not None:
        candidates = [i for i in candidates if i > after]
    if not candidates:
        return default
    if prefer:
        preferred = [i for i in candidates if prefer in header[i].lower()]
        if preferred:
            return preferred[0]
    return candidates[0]


def read_input_csv(path: str) -> list:
    """Read addresses from the input CSV using a positional reader.

    Each row dict includes 'Input Row #' — the 1-based row number from the CSV
    (excluding the header), so it matches the line the user sees in Excel."""
    rows = []
    with open(path, "r", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if not header:
            return []

        logger.info(f"[INPUT] CSV Header: {header}")

        name_idx = _find_column(header, "name", avoid="agent", default=0)
        addr_idx = _find_column(header, "addres", prefer="property", avoid="mail", default=1)
        city_idx = _find_column(header, "city", prefer="property", avoid="maul", default=2)
        state_idx = _find_column(header, "state", prefer="property", default=3)

        # Mailing block. Its address is the "mail…" column that is an address
        # (not the Email column); its City/State are located by POSITION after
        # that address column, because the real file misspells them ("Maul
        # City") and repeats "State"/"Zip Code" so a name match is unreliable.
        mail_addr_idx = _find_column(header, "mail", prefer="addres", avoid="email")
        mail_city_idx = _find_column(header, "city", after=mail_addr_idx) if mail_addr_idx is not None else None
        mail_state_idx = _find_column(header, "state", after=mail_addr_idx) if mail_addr_idx is not None else None

        logger.info(f"[INPUT] Column map: Name={name_idx}, Addr={addr_idx}, "
                    f"City={city_idx}, State={state_idx} | "
                    f"MailAddr={mail_addr_idx}, MailCity={mail_city_idx}, MailState={mail_state_idx}")

        def cell(line, idx):
            return line[idx].strip() if idx is not None and len(line) > idx else ""

        for row_num, line in enumerate(reader, start=2):  # row 1 is the header
            if not line or not any(c.strip() for c in line):
                continue
            rows.append({
                "Input Row #": row_num,
                "Target Name": cell(line, name_idx),
                "Property Address": cell(line, addr_idx),
                "Property City": cell(line, city_idx),
                "Property State": cell(line, state_idx),
                "Mailing Address": cell(line, mail_addr_idx),
                "Mailing City": cell(line, mail_city_idx),
                "Mailing State": cell(line, mail_state_idx),
            })
    logger.info(f"[INPUT] Loaded {len(rows)} rows from {path}")
    return rows


# ── Cross-process lock on results.csv ───────────────────────
# Several scrapers (one per scraper profile) share one results.csv. Saving a
# row is read-modify-write of the whole file, so two scrapers saving at the
# same moment would each write back the file *without* the other's new row.
# Every read-modify-write therefore holds an OS lock on "<results>.lock". The
# lock belongs to the process, so it is released even if a scraper crashes.
_LOCK_TIMEOUT = 60   # seconds


@contextlib.contextmanager
def results_lock(output_path: str, timeout: float = _LOCK_TIMEOUT):
    lock_path = output_path + ".lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o666)
    locked = False
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                if msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:  # pragma: no cover - non-Windows
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{lock_path} stayed locked for {timeout:.0f}s")
                time.sleep(0.05)
        yield
    finally:
        if locked:
            try:
                if msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:  # pragma: no cover
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


# ── Resume support ──────────────────────────────────────────
def _load_completed_rows_unlocked(output_path: str) -> dict:
    """Return {'Input Row #': Status} for rows already present in the output CSV.

    Used to resume a run without re-scraping rows saved previously (the status
    lets the caller offer to re-try FAILED rows). Returns an empty dict if the
    file is missing, empty, or unreadable. Rows saved before the 'Status'
    column existed count as SUCCESS."""
    completed = {}
    if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
        return completed
    try:
        with open(output_path, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames and "Input Row #" not in reader.fieldnames:
                logger.warning("!" * 60)
                logger.warning(f"[RESUME] {os.path.basename(output_path)} is in an OLD format "
                               "without the 'Input Row #' column.")
                logger.warning("[RESUME] Resume CANNOT skip its rows — re-runs will append duplicates.")
                logger.warning("[RESUME] Archive it (e.g. rename to results_old.csv) to start clean.")
                logger.warning("!" * 60)
                return completed
            for record in reader:
                raw = (record.get("Input Row #") or "").strip()
                if raw.isdigit():
                    status = (record.get("Status") or "").strip() or STATUS_SUCCESS
                    completed[int(raw)] = status
    except Exception as e:
        logger.warning(f"[RESUME] Could not read existing results ({e}); starting fresh")
    return completed


# ── Results CSV output ──────────────────────────────────────
# Outcome ranking: a real result must never be overwritten by a later
# placeholder, but a placeholder IS replaced when the row later succeeds
# (e.g. on --retry-failed). Unknown/blank status is treated as data (2) so a
# legacy row is never clobbered by a FAILED placeholder.
_STATUS_PRIORITY = {"SUCCESS": 3, "LOW_CONFIDENCE": 2, "NOT_FOUND": 1,
                    "INPUT_ERROR": 0, "FAILED": 0}


def _priority(record: dict) -> int:
    return _STATUS_PRIORITY.get((record.get("Status") or "").strip(), 2)


def _row_key(record: dict) -> str:
    return str(record.get("Input Row #", "")).strip()


def _fallback_path(output_path: str) -> str:
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    return output_path.replace(".csv", f"_{timestamp}.csv")


def _read_existing(output_path: str):
    """Return the existing results as a list of dict rows, or None if the file
    is missing/empty or in an old format without 'Input Row #' (can't merge)."""
    if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
        return []
    with open(output_path, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames and "Input Row #" not in reader.fieldnames:
            return None
        return list(reader)


def _write_all(output_path: str, records: list):
    """Atomically rewrite the whole results file (temp file + os.replace) so a
    crash mid-write can't corrupt it and the header is written exactly once."""
    tmp = output_path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_FIELDNAMES, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)
    os.replace(tmp, output_path)


def _append_fallback(data: dict, output_path: str):
    """Last-resort append to a timestamped copy when the main file is locked
    (open in Excel), so a row is never lost."""
    fallback = _fallback_path(output_path)
    try:
        exists = os.path.exists(fallback) and os.path.getsize(fallback) > 0
        with open(fallback, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=OUTPUT_FIELDNAMES, extrasaction="ignore")
            if not exists:
                writer.writeheader()
            writer.writerow(data)
        logger.info(f"[OUTPUT] Backup saved to: {fallback}")
    except Exception as e:
        logger.error(f"[ERROR] Fallback save failed: {e}")


def _save_single_result_unlocked(data: dict, output_path: str):
    """Upsert a single result row by 'Input Row #' so the file always holds one
    row per input location: a new row replaces an existing one of equal-or-lower
    outcome rank (a real result overwrites a FAILED/NOT_FOUND placeholder, never
    the reverse). On PermissionError (file open in Excel) falls back to a
    timestamped copy so data isn't lost."""
    try:
        existing = _read_existing(output_path)
        if existing is None:
            # Old-format file we can't safely merge — append as-is (legacy).
            with open(output_path, "a", newline="", encoding="utf-8") as f:
                csv.DictWriter(f, fieldnames=OUTPUT_FIELDNAMES,
                               extrasaction="ignore").writerow(data)
            logger.info(f"[OUTPUT] Appended row {data.get('Input Row #', '?')} (old-format file)")
            return True

        order, by_key = [], {}
        for rec in existing:
            k = _row_key(rec)
            if k not in by_key:
                order.append(k)
            by_key[k] = rec

        key = _row_key(data)
        if key and key in by_key:
            if _priority(data) >= _priority(by_key[key]):
                by_key[key] = data
        else:
            if key not in by_key:
                order.append(key)
            by_key[key] = data

        _write_all(output_path, [by_key[k] for k in order])
        logger.info(f"[OUTPUT] Saved row {data.get('Input Row #', '?')} to {output_path}")
        return True
    except PermissionError:
        logger.error(f"[ERROR] COULD NOT SAVE TO {output_path} — file is open in another program")
        _append_fallback(data, output_path)
        return False


def save_results(results: list, output_path: str):
    """Upsert a list of results (each by 'Input Row #'). The live run uses
    save_single_result for crash safety; this is for batch flushes."""
    for record in results:
        save_single_result(record, output_path)


def _dedupe_results_file_unlocked(output_path: str) -> int:
    """Collapse the results file to one row per 'Input Row #', keeping the
    highest-ranked outcome and preserving first-seen order. Returns the number
    of rows removed. No-op (returns 0) if the file is missing or old-format."""
    existing = _read_existing(output_path)
    if not existing:
        return 0
    order, by_key = [], {}
    for rec in existing:
        k = _row_key(rec)
        if k in by_key:
            if _priority(rec) >= _priority(by_key[k]):
                by_key[k] = rec
        else:
            by_key[k] = rec
            order.append(k)
    deduped = [by_key[k] for k in order]
    removed = len(existing) - len(deduped)
    if removed:
        _write_all(output_path, deduped)
        logger.info(f"[OUTPUT] Deduped {output_path}: removed {removed} duplicate row(s)")
    return removed



# ── Locked entry points (safe with several scrapers on one results.csv) ─────
def load_completed_rows(output_path: str) -> dict:
    """Return {'Input Row #': Status} for rows already present in the output CSV
    (see _load_completed_rows_unlocked), read under the results lock."""
    if not os.path.exists(output_path):
        return {}
    try:
        with results_lock(output_path):
            return _load_completed_rows_unlocked(output_path)
    except TimeoutError:
        logger.warning("[RESUME] results.csv is busy (another scraper?) — reading it unlocked")
        return _load_completed_rows_unlocked(output_path)


def save_single_result(data: dict, output_path: str):
    """Upsert one result row by 'Input Row #' (see _save_single_result_unlocked),
    holding the results lock so another scraper's save can't erase this row or
    be erased by it. If the lock can't be had, the row goes to a timestamped
    copy rather than being lost — and any such copies are merged back the next
    time a save succeeds."""
    try:
        with results_lock(output_path):
            saved = _save_single_result_unlocked(data, output_path)
            if saved and _backup_files(output_path):
                try:
                    _merge_backups_unlocked(output_path)
                except PermissionError:
                    pass   # still open in Excel: merge at a later save / export
    except TimeoutError as e:
        logger.error(f"[ERROR] {e} — saving this row to a backup copy instead")
        _append_fallback(data, output_path)


# Backup copies written while results.csv was locked (open in Excel, usually):
# "results_YYYYMMDD_HHMMSS.csv". Measured 2026-12-10: 18 rows (#52-#69, 12 of them
# SUCCESS) sat in 19 such files, absent from results.csv and results.xlsx, and
# resume would have scraped them again — nothing ever merged them back.
_BACKUP_RE = re.compile(r"_(\d{8})_(\d{6})\.csv$")
BACKUP_DIRNAME = "results_backups"


def _backup_files(output_path: str) -> list:
    folder = os.path.dirname(os.path.abspath(output_path))
    stem = os.path.splitext(os.path.basename(output_path))[0]
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return sorted(os.path.join(folder, n) for n in names
                  if n.startswith(stem + "_") and _BACKUP_RE.search(n))


def _merge_backups_unlocked(output_path: str) -> int:
    """Fold every backup copy into results.csv (best outcome per row wins),
    then move the merged copies into results_backups/. Returns rows merged."""
    files = _backup_files(output_path)
    if not files:
        return 0
    merged = 0
    existing = _read_existing(output_path)
    if existing is None:            # old-format main file: can't merge safely
        return 0
    order, by_key = [], {}
    for rec in existing:
        k = _row_key(rec)
        if k not in by_key:
            order.append(k)
        by_key[k] = rec
    for path in files:
        try:
            with open(path, "r", newline="", encoding="utf-8") as f:
                for rec in csv.DictReader(f):
                    k = _row_key(rec)
                    if not k:
                        continue
                    if k not in by_key:
                        order.append(k)
                        by_key[k] = rec
                        merged += 1
                    elif _priority(rec) > _priority(by_key[k]):
                        by_key[k] = rec
                        merged += 1
        except OSError as e:
            logger.warning(f"[OUTPUT] Could not read backup {os.path.basename(path)}: {e}")
            return 0
    _write_all(output_path, [by_key[k] for k in order])
    dest = os.path.join(os.path.dirname(os.path.abspath(output_path)), BACKUP_DIRNAME)
    os.makedirs(dest, exist_ok=True)
    for path in files:
        try:
            os.replace(path, os.path.join(dest, os.path.basename(path)))
        except OSError:
            pass
    logger.info(f"[OUTPUT] Merged {merged} row(s) from {len(files)} backup file(s) into "
                f"{os.path.basename(output_path)} (backups moved to {BACKUP_DIRNAME}/)")
    return merged


def merge_backup_files(output_path: str) -> int:
    """Merge stranded backup copies into results.csv now (under the lock)."""
    if not _backup_files(output_path) or not os.path.exists(output_path):
        return 0
    with results_lock(output_path):
        return _merge_backups_unlocked(output_path)


def dedupe_results_file(output_path: str) -> int:
    """Collapse the results file to one row per 'Input Row #' (see
    _dedupe_results_file_unlocked), under the results lock."""
    if not os.path.exists(output_path):
        return 0
    with results_lock(output_path):
        return _dedupe_results_file_unlocked(output_path)


# ── xlsx export ─────────────────────────────────────────────
# Per-column display widths (by header name). Columns not listed fall back to
# an auto width based on their longest value.
_COL_WIDTHS = {
    "Input Row #": 10, "Target Name": 22, "Source": 10,
    "Property Address": 26, "Property City": 16, "Property State": 9, "Property Zip": 11,
    "Mailing Address": 26, "Mailing City": 16, "Mailing State": 9, "Mailing Zip": 11,
    "Phone Numbers": 42, "Emails": 38, "Agent Name": 22, "Agent Address": 42,
    "Match Score": 12, "Status": 16,
}
# Columns whose values are long " | "-joined lists — wrap them so the row stays
# readable instead of one very wide line.
_WRAP_COLS = {"Phone Numbers", "Emails", "Agent Address", "Mailing Address"}
# Status value -> (fill RGB, font RGB) for at-a-glance scanning.
_STATUS_STYLE = {
    "SUCCESS": ("C6EFCE", "006100"),
    "LOW_CONFIDENCE": ("FFEB9C", "9C6500"),
    "NOT_FOUND": ("D9D9D9", "595959"),
    "INPUT_ERROR": ("FFD9B3", "9C4A00"),
    "FAILED": ("FFC7CE", "9C0006"),
}


# ── The client's own sheet layout ───────────────────────────
# The client keeps one sheet: their input columns (Name, Addresse, City, …,
# PH NO, Email, Agent Name, Agent Address) with the contact columns filled in —
# phones as multi-line blocks (number / type / carrier / "Last reported in …"),
# one email per line (as the client's own cells have them), and "not found" in
# PH NO when the site has nobody.
NOT_FOUND_TEXT = "not found"
_FILLED_STATUSES = {"SUCCESS", "LOW_CONFIDENCE"}


def _client_col(header, kind):
    """Index of the client's PH NO / Email / Agent Name / Agent Address column."""
    for i, h in enumerate(header):
        n = re.sub(r"[^a-z]", " ", (h or "").lower()).split()
        joined = " ".join(n)
        if kind == "phone" and (n[:1] == ["ph"] or "phone" in joined or "phones" in n):
            return i
        if kind == "email" and (any(w in ("email", "emails") for w in n) or "e mail" in joined):
            return i
        if kind == "agent_name" and "agent" in n and "name" in n:
            return i
        if kind == "agent_address" and "agent" in n and any(w.startswith("addres") for w in n):
            return i
    return None


def _as_phone_blocks(value: str) -> str:
    """Results saved before phone blocks existed hold "a | b | c"; show those
    one number per block too, so the column reads the same everywhere."""
    from web_crawler.records import format_phone_blocks, parse_phone_details

    value = (value or "").strip()
    if value and "\n" not in value and "|" in value:
        return format_phone_blocks([p.strip() for p in value.split("|") if p.strip()])
    if "\n" in value:
        # Re-write saved blocks in the client's wording ("LandLine/Services",
        # "Last reported in July of 2021", number/type/carrier/date order) —
        # rows saved before that normalisation existed read the same as new ones.
        # Parse + rebuild reproduces the client's own cells exactly.
        entries = parse_phone_details(value)
        if entries:
            return format_phone_blocks(entries)
    return value


def as_email_lines(value: str) -> str:
    """Pure: results.csv keeps emails " | "-joined; the client's sheet has one
    email per line in the cell."""
    value = (value or "").replace("\r\n", "\n")
    parts = [p.strip() for chunk in value.split("\n") for p in chunk.split("|")]
    return "\n".join(p for p in parts if p)


def build_client_rows(input_rows: list, results: list):
    """Pure: the client's sheet — every input row, in input order, with the
    contact columns filled from *results* (dicts keyed by "Input Row #").

    Returns ``(header, rows, statuses)``; *statuses* holds each row's result
    status ("" when the row has no usable result) for highlighting. Rows the
    scraper has not reached, or that FAILED, keep what the input already had."""
    if not input_rows:
        return [], [], []
    header = list(input_rows[0])
    cols = {}
    for kind, title in (("phone", "PH NO"), ("email", "Email"),
                        ("agent_name", "Agent Name"), ("agent_address", "Agent Address")):
        idx = _client_col(header, kind)
        if idx is None:
            header.append(title)
            idx = len(header) - 1
        cols[kind] = idx

    by_row = {}
    for rec in results or []:
        raw = str(rec.get("Input Row #", "")).strip()
        if raw.isdigit():
            prev = by_row.get(int(raw))
            if prev is None or _priority(rec) >= _priority(prev):
                by_row[int(raw)] = rec

    # Results are keyed by row NUMBER; if the input file was edited since they
    # were scraped, row 7 may now be a different person. Only fill a row whose
    # name still matches the name the result was scraped for.
    name_idx = _find_column(header, "name", avoid="agent", default=0)

    def _norm(s):
        return " ".join((s or "").lower().split())

    rows, statuses = [], []
    skipped = 0
    for row_num, line in enumerate(input_rows[1:], start=2):   # same numbering as read_input_csv
        out = list(line) + [""] * (len(header) - len(line))
        rec = by_row.get(row_num)
        if rec and (rec.get("Target Name") or "").strip() and \
                _norm(rec.get("Target Name")) != _norm(out[name_idx] if name_idx is not None else ""):
            skipped += 1
            rec = None
        status = (rec.get("Status") or "").strip() if rec else ""
        if rec and status in _FILLED_STATUSES:
            out[cols["phone"]] = _as_phone_blocks(rec.get("Phone Numbers", ""))
            out[cols["email"]] = as_email_lines(rec.get("Emails"))
            out[cols["agent_name"]] = (rec.get("Agent Name") or "").strip()
            out[cols["agent_address"]] = (rec.get("Agent Address") or "").strip()
        elif rec and status == "NOT_FOUND":
            out[cols["phone"]] = NOT_FOUND_TEXT
            out[cols["email"]] = ""
            out[cols["agent_name"]] = ""
            out[cols["agent_address"]] = ""
        else:
            status = ""
        rows.append(out)
        statuses.append(status)
    if skipped:
        logger.warning(f"[XLSX] {skipped} saved result(s) were for a different name than the "
                       "input row now holds (input.csv changed since?) — left those rows as "
                       "the input has them. Re-scrape them with --no-resume to refresh.")
    return header, rows, statuses


def _write_client_sheet(ws, header, rows, statuses):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    ws.append(header)
    for row in rows:
        ws.append(row)
    # Bold on cyan, like the client's own sheet.
    header_fill = PatternFill("solid", fgColor="00FFFF")
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = header_fill
    ws.freeze_panes = "A2"
    wide = {_client_col(header, k): w for k, w in
            (("phone", 46), ("email", 40), ("agent_address", 40), ("agent_name", 22))}
    top_wrap = Alignment(vertical="top", wrap_text=True)
    top = Alignment(vertical="top")
    for i, name in enumerate(header, start=1):
        letter = get_column_letter(i)
        if (i - 1) in wide:
            ws.column_dimensions[letter].width = wide[i - 1]
        else:
            longest = max((len(str(r[i - 1]).split("\n")[0]) for r in rows if len(r) >= i),
                          default=8)
            ws.column_dimensions[letter].width = min(max(longest + 2, len(name or "") + 2, 8), 30)
        wrap = (i - 1) in wide
        for r in range(2, ws.max_row + 1):
            ws.cell(row=r, column=i).alignment = top_wrap if wrap else top
    # A LOW_CONFIDENCE match may be the wrong person: tint its contact cells so
    # it gets a second look (details on the "Run details" sheet).
    tint = PatternFill("solid", fgColor="FFF2CC")
    contact_cols = [c for c in wide if c is not None]
    for r, status in enumerate(statuses, start=2):
        if status == "LOW_CONFIDENCE":
            for c in contact_cols:
                ws.cell(row=r, column=c + 1).fill = tint


def export_xlsx(csv_path: str, xlsx_path: str, input_csv: str = None) -> bool:
    """Export results.csv to a professionally formatted results.xlsx.

    The CSV remains the crash-safe source of truth; the xlsx is a derived view:
    a styled, auto-filtered "Results" table (bold + frozen header, tuned column
    widths, wrapped long fields, colour-coded Status) plus a "Summary" sheet of
    per-status counts. Returns True on success, False if there was nothing to
    export. Raises on a locked xlsx so the caller can report it clearly."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    if not os.path.exists(csv_path) or os.path.getsize(csv_path) == 0:
        logger.warning(f"[XLSX] No data to export — {csv_path} is missing or empty.")
        return False

    # Under the results lock: another scraper may be rewriting the file.
    try:
        with results_lock(csv_path):
            with open(csv_path, "r", newline="", encoding="utf-8") as f:
                rows = list(csv.reader(f))
    except TimeoutError:
        with open(csv_path, "r", newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
    if not rows:
        logger.warning(f"[XLSX] No rows found in {csv_path}.")
        return False

    header = rows[0]
    data_rows = rows[1:]
    col_index = {name: i for i, name in enumerate(header)}

    wb = Workbook()
    client_written = False
    if input_csv and os.path.exists(input_csv):
        try:
            with open(input_csv, "r", newline="", encoding="utf-8-sig") as f:
                input_rows = list(csv.reader(f))
            records = [dict(zip(header, r)) for r in data_rows]
            c_header, c_rows, c_status = build_client_rows(input_rows, records)
            if c_header:
                cs = wb.active
                cs.title = "Results"
                _write_client_sheet(cs, c_header, c_rows, c_status)
                client_written = True
                filled = sum(1 for s in c_status if s)
                logger.info(f"[XLSX] 'Results' sheet in the input file's layout: "
                            f"{len(c_rows)} row(s), {filled} filled from this scrape")
        except Exception as e:
            logger.warning(f"[XLSX] Could not build the input-layout sheet ({e}); "
                           "exporting the detailed table only.")
            wb = Workbook()
            client_written = False
    if client_written:
        ws = wb.create_sheet("Run details")
    else:
        ws = wb.active
        ws.title = "Results"
    for row in rows:
        ws.append(row)

    # Header: dark-blue fill, white bold, centered, frozen + auto-filtered.
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(bold=True, color="FFFFFF")
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = center
    ws.row_dimensions[1].height = 28
    ws.freeze_panes = "A2"
    last_col = get_column_letter(len(header))
    ws.auto_filter.ref = f"A1:{last_col}{ws.max_row}"

    # Column widths + wrapping for long-list columns.
    top_wrap = Alignment(vertical="top", wrap_text=True)
    top = Alignment(vertical="top")
    for i, name in enumerate(header, start=1):
        letter = get_column_letter(i)
        if name in _COL_WIDTHS:
            ws.column_dimensions[letter].width = _COL_WIDTHS[name]
        else:
            longest = max((len(str(r[i - 1])) for r in rows if len(r) >= i), default=10)
            ws.column_dimensions[letter].width = min(max(longest + 2, 10), 60)
        wrap = name in _WRAP_COLS
        for r in range(2, ws.max_row + 1):
            ws.cell(row=r, column=i).alignment = top_wrap if wrap else top

    # Colour-code the Status cells.
    status_col = col_index.get("Status")
    counts = {}
    if status_col is not None:
        for r, drow in enumerate(data_rows, start=2):
            status = drow[status_col] if len(drow) > status_col else ""
            counts[status] = counts.get(status, 0) + 1
            style = _STATUS_STYLE.get(status)
            if style:
                fill_rgb, font_rgb = style
                cell = ws.cell(row=r, column=status_col + 1)
                cell.fill = PatternFill("solid", fgColor=fill_rgb)
                cell.font = Font(bold=True, color=font_rgb)

    # Thin borders across the table for a clean grid.
    thin = Side(style="thin", color="D0D0D0")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for row in ws.iter_rows(min_row=1, max_row=ws.max_row, max_col=len(header)):
        for cell in row:
            cell.border = border

    # Summary sheet: per-status counts + total. (Results stays the active sheet.)
    summary = wb.create_sheet("Summary")
    summary.append(["Status", "Count"])
    for cell in summary[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = center
    order = ["SUCCESS", "LOW_CONFIDENCE", "NOT_FOUND", "INPUT_ERROR", "FAILED"]
    for status in order + [s for s in counts if s not in order]:
        if status in counts:
            summary.append([status, counts[status]])
            style = _STATUS_STYLE.get(status)
            if style:
                summary.cell(row=summary.max_row, column=1).fill = PatternFill("solid", fgColor=style[0])
                summary.cell(row=summary.max_row, column=1).font = Font(bold=True, color=style[1])
    summary.append(["TOTAL", len(data_rows)])
    summary.cell(row=summary.max_row, column=1).font = Font(bold=True)
    summary.cell(row=summary.max_row, column=2).font = Font(bold=True)
    summary.column_dimensions["A"].width = 18
    summary.column_dimensions["B"].width = 10

    wb.save(xlsx_path)
    logger.info(f"[XLSX] Exported {len(data_rows)} data row(s) to {xlsx_path}")
    return True
