"""Bank of America parsers: checking/savings CSV exports, credit-card eStmt PDFs and the
credit-card year-end summary PDF (docs/reference.md, "Module contract").

    sniff_csv(path) -> bool
    sniff_pdf(path) -> 'bofa-estmt' | 'bofa-estmt-deposit' | 'bofa-yes' | None
    parse_csv(path, rules) -> ParsedFile      # source 'bofa-csv', rank 3
    parse_estmt(path, rules) -> ParsedFile    # source 'bofa-estmt', rank 3; NotMine for deposit statements
    parse_yes(path, rules) -> ParsedFile      # source 'bofa-yes', rank 1, window = that calendar year

PDF text comes from `pdftotext -layout <path> -` through a pipe (no temp files). The parsing
itself lives in pure helpers (sniff_pdf_text, parse_csv_text, parse_estmt_text,
parse_yes_text) that the tests feed with synthetic text.

A file is validated as a whole before anything is returned (balance chain, section totals,
summary identities); any mismatch raises model.ParseError with a data-free message and the
whole file is rejected. Amounts go through model.to_cents (exact), descriptions through
model.mask_digits. Sign convention (docs/reference.md, "Ledger conventions"): the CSV is already in the
owner's perspective; card statements and the year-end summary print the card's and are
flipped here (charges < 0, payments > 0), while Statement keeps the printed numbers.

Read-only toward money. Stdlib only.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
import subprocess
from pathlib import Path

import model as M

SRC_CSV, SRC_ESTMT, SRC_YES = "bofa-csv", "bofa-estmt", "bofa-yes"
DEPOSIT = "bofa-estmt-deposit"

_DAY = dt.timedelta(days=1)
_MONEY = r"(-?\$-?[\d,]+\.\d\d)(?!\d)"          # a printed dollar amount, e.g. -$1,234.56
_MONTHS = {m: i for i, m in enumerate(
    ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
     "November", "December"), 1)}


# --------------------------------------------------------------------- helpers
def _mdy(s: str) -> dt.date:
    """'MM/DD/YYYY' -> date."""
    try:
        return dt.datetime.strptime(s.strip(), "%m/%d/%Y").date()
    except ValueError:
        raise M.ParseError("bad date") from None


def _lines(text: str) -> list[str]:
    """pdftotext output -> lines (form feeds separate pages)."""
    return text.replace("\r", "").replace("\f", "\n").split("\n")


def _squash(s: str) -> str:
    """Collapse the column gaps that -layout puts inside a description."""
    return " ".join(s.split())


_ARCHIVE_PREFIX = re.compile(r"^\d{8}_[0-9a-f]{8}_")
_CSV_COLLISION = re.compile(r"-\d+(?=\.csv$)", re.I)


def _original_name(name: str) -> str:
    """The download's basename for an archived copy (ingest stores
    raw/<source>/<YYYYMMDD>_<sha8>_<basename>, and rebuild re-parses those); other names are
    kept. PDFs keep a collision suffix (-1, -2, ...): eStmt names themselves end in -DD."""
    return _ARCHIVE_PREFIX.sub("", name, count=1)


def _original_csv_name(name: str) -> str:
    """_original_name, also dropping the collision suffix that archiving adds before '.csv'
    (only from archived names; BofA's export names never end in -digits)."""
    base = _original_name(name)
    return name if base == name else _CSV_COLLISION.sub("", base, count=1)


def _pdftotext(path) -> str:
    """Text of a PDF via `pdftotext -layout <path> -` (stdout only, no temp files). The path is
    made absolute so a file name starting with '-' cannot be read as an option."""
    try:
        r = subprocess.run(["pdftotext", "-layout", str(Path(path).absolute()), "-"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
    except FileNotFoundError:
        raise M.ParseError("pdftotext is not installed") from None
    except subprocess.TimeoutExpired:
        raise M.ParseError("pdftotext timed out") from None
    except OSError:
        raise M.ParseError("pdftotext failed") from None
    if r.returncode != 0:
        raise M.ParseError("pdftotext failed")
    return r.stdout.decode("utf-8", "replace")


def _label_values(text: str, label: str, value: str) -> list[str]:
    """Every `value` printed right after `label` on the same line (case-sensitive: the
    statement's lowercase prose and UPPERCASE section totals reuse the same words)."""
    words = r"[ \t]+".join(re.escape(w) for w in label.split())
    return [m.group(1) for m in re.finditer(rf"(?<![A-Za-z]){words}[ \t]+{value}", text)]


def _only(values: set, label: str, required: bool = True):
    if len(values) > 1:
        raise M.ParseError(f"{label}: conflicting values")
    if not values:
        if required:
            raise M.ParseError(f"{label}: not found")
        return None
    return next(iter(values))


def _money_after(text: str, label: str, required: bool = True) -> int | None:
    return _only({M.to_cents(v) for v in _label_values(text, label, _MONEY)}, label, required)


def _date_after(text: str, label: str, required: bool = True) -> dt.date | None:
    return _only({_mdy(v) for v in _label_values(text, label, r"(\d\d/\d\d/\d{4})")}, label, required)


# ---------------------------------------------------------------------- sniff
CSV_FIRST_LINE = "Description,,Summary Amt."


def sniff_csv(path) -> bool:
    """True when the first line (BOM stripped) is BofA's account-export summary header."""
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return False
    try:
        first = head.split(b"\n", 1)[0].decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    return first.strip() == CSV_FIRST_LINE


def sniff_pdf_text(text: str) -> str | None:
    """Classify pdftotext output: 'bofa-yes' | 'bofa-estmt' (card) | 'bofa-estmt-deposit' | None.
    All three require the bank's name, so another issuer's statement is never claimed."""
    low = text.lower()
    if "bank of america" not in low and "bankofamerica" not in low:
        return None
    if "year-end summary of credit card transactions" in text:
        return SRC_YES
    if re.search(r"Account ?#", text) and "Credit Line" in text and "Payment Due Date" in text:
        return SRC_ESTMT
    if "Credit Line" not in text and ("Beginning balance on" in text or "Deposits and other additions" in text):
        return DEPOSIT
    return None


def sniff_pdf(path) -> str | None:
    """sniff_pdf_text of the PDF's text; None for non-PDFs and files pdftotext cannot read
    (fails closed: an unrecognized file stays in Downloads)."""
    try:
        with open(path, "rb") as f:
            if b"%PDF-" not in f.read(1024):
                return None
        text = _pdftotext(path)
    except (OSError, M.ParseError):
        return None
    return sniff_pdf_text(text)


# ------------------------------------------------------------------------ CSV
_CSV_HEADER = ["Date", "Description", "Amount", "Running Bal."]
_CSV_BEGIN = re.compile(r"Beginning balance as of (\d\d/\d\d/\d{4})")
_CSV_END = re.compile(r"Ending balance as of (\d\d/\d\d/\d{4})")
_DESC_DATE = re.compile(r"\S\s+(\d\d)/(\d\d)(?=\s|$)")   # 'MERCHANT 01/02 MOBILE PURCHASE ...'


def _csv_account(rules: dict, file_name: str) -> str:
    """The first [accounts.*] whose csv_name regex re.search-es the file's basename."""
    for key, acct in M.accounts(rules).items():
        pattern = acct.get("csv_name")
        if not pattern:
            continue
        try:
            if re.search(str(pattern), file_name):
                return key
        except re.error:
            raise M.ParseError("invalid csv_name pattern in rules.toml") from None
    raise M.ParseError("no account csv_name matches the file name")


def _desc_date(desc: str, posted: dt.date) -> dt.date:
    """Transaction date embedded in a debit-card description: the first MM/DD token after the
    merchant, in the posting year unless that lands more than ~2 months after the posting date
    (then the year before: a December purchase posted in January). Else the posting date."""
    m = _DESC_DATE.search(desc)
    if not m:
        return posted
    month, day = int(m.group(1)), int(m.group(2))
    try:
        d = dt.date(posted.year, month, day)
        if d > posted + dt.timedelta(days=62):
            d = dt.date(posted.year - 1, month, day)
    except ValueError:
        return posted
    return d


def parse_csv(path, rules) -> M.ParsedFile:
    """BofA checking/savings export ("Checking account.csv"); the account comes from the
    basename via rules [accounts.*].csv_name (an archived copy maps by its original name)."""
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", "replace")
    return parse_csv_text(text, rules, Path(path).name)


def parse_csv_text(text: str, rules: dict, file_name: str) -> M.ParsedFile:
    file_name = _original_csv_name(file_name)
    try:
        rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""))]
    except csv.Error:
        raise M.ParseError("malformed csv") from None
    if not rows or rows[0][:3] != ["Description", "", "Summary Amt."]:
        raise M.NotMine("not a BofA account export")
    key = _csv_account(rules, file_name)

    # summary block, up to the transaction header
    summary: dict[str, tuple[dt.date | None, int]] = {}
    i = 1
    while i < len(rows) and rows[i][:4] != _CSV_HEADER:
        cells, i = rows[i], i + 1
        if not any(cells):
            continue
        label, amount = cells[0], (cells[2] if len(cells) > 2 else "")
        if m := _CSV_BEGIN.fullmatch(label):
            item = ("begin", _mdy(m.group(1)))
        elif m := _CSV_END.fullmatch(label):
            item = ("end", _mdy(m.group(1)))
        elif label in ("Total credits", "Total debits"):
            item = (label.split()[1], None)
        else:
            raise M.ParseError("unexpected line in the csv summary")
        if item[0] in summary:
            raise M.ParseError("duplicate line in the csv summary")
        summary[item[0]] = (item[1], M.to_cents(amount))
    if i >= len(rows):
        raise M.ParseError("csv transaction header missing")
    if set(summary) != {"begin", "end", "credits", "debits"}:
        raise M.ParseError("csv summary incomplete")
    begin_d, begin_c = summary["begin"]
    end_d, end_c = summary["end"]
    if begin_d > end_d:
        raise M.ParseError("csv period is reversed")

    # rows: the running balance must chain from the beginning balance
    txns: list[M.RawTxn] = []
    run, credits, debits, first = begin_c, 0, 0, True
    for cells in rows[i + 1:]:
        if not any(cells):
            continue
        if len(cells) < 4 or any(cells[4:]):
            raise M.ParseError("csv row has the wrong number of fields")
        date_s, desc, amount, running = cells[:4]
        posted = _mdy(date_s)
        if first and not amount and desc.startswith("Beginning balance as of"):
            first = False
            if M.to_cents(running) != begin_c:
                raise M.ParseError("beginning balance row does not match the summary")
            continue
        first = False
        if not amount or not running:
            raise M.ParseError("csv row without amount or running balance")
        cents, bal = M.to_cents(amount), M.to_cents(running)
        if run + cents != bal:
            raise M.ParseError("running balance mismatch")
        run = bal
        if not begin_d <= posted <= end_d:
            raise M.ParseError("csv row outside the export period")
        if cents > 0:
            credits += cents
        else:
            debits += cents
        txns.append(M.RawTxn(account=key, posted=posted.isoformat(), date=_desc_date(desc, posted).isoformat(),
                             cents=cents, desc_raw=M.mask_digits(desc), source=SRC_CSV,
                             extra={"running_cents": bal}))
    if begin_c + credits + debits != end_c:
        raise M.ParseError("csv ending balance mismatch")
    if credits != summary["credits"][1]:
        raise M.ParseError("csv total credits mismatch")
    if debits != -abs(summary["debits"][1]):
        raise M.ParseError("csv total debits mismatch")

    return M.ParsedFile(
        source=SRC_CSV, rank=M.RANK[SRC_CSV], accounts=[key],
        windows={key: (begin_d.isoformat(), end_d.isoformat())}, txns=txns,
        balances=[M.Balance(key, (begin_d - _DAY).isoformat(), begin_c, "csv_begin", SRC_CSV),
                  M.Balance(key, end_d.isoformat(), end_c, "csv_end", SRC_CSV)],
        file_name=file_name)


# ---------------------------------------------------------------- card eStmt
SECTIONS = ("payments", "purchases", "fees", "interest")
_HEADINGS = {"Payments and Other Credits": "payments", "Purchases and Adjustments": "purchases",
             "Fees": "fees", "Interest Charged": "interest"}
_TOTAL_NAMES = {"PAYMENTS AND OTHER CREDITS": "payments", "PURCHASES AND ADJUSTMENTS": "purchases",
                "FEES": "fees", "INTEREST CHARGED": "interest"}
_SUMMARY_LABELS = {"payments": "Payments and Other Credits", "purchases": "Purchases and Adjustments",
                   "fees": "Fees Charged", "interest": "Interest Charged"}
_CONTINUED = re.compile(r"\s*\(?continued\)?$", re.I)
_TOTAL = re.compile(r"\bTOTAL\s+([A-Z][A-Z ]*?)\s+FOR\s+THIS\s+PERIOD\s+" + _MONEY)
# trans date, posting date, description, reference (last 4), account (last 4), amount
_TXN = re.compile(r"^\s*(\d\d/\d\d)\s+(\d\d/\d\d)\s+(.+?)\s+(?:(\d{4})\s+(\d{4})\s+)?(-?[\d,]+\.\d\d)\s*$")
_CARD_NO = re.compile(r"Account(?:[ \t]?#|[ \t]+Number:)[ \t]*(?:[\dX*]{4}[ \t]){3}(\d{4})(?!\d)")
_MONTH_RX = "|".join(_MONTHS)
_PERIOD = re.compile(rf"\b({_MONTH_RX})[ \t]+(\d{{1,2}})(?:,[ \t]*(\d{{4}}))?[ \t]*-[ \t]*"
                     rf"({_MONTH_RX})[ \t]+(\d{{1,2}}),[ \t]*(\d{{4}})")
_PROMO = re.compile(r"Promotional APR[ \t]+[\d.]+%.*?(\d\d/\d\d/\d{4})")
_CITY = re.compile(r"^ {0,40}([A-Z][A-Z.'-]*(?: [A-Z][A-Z.'-]*)*) ([A-Z]{2}) +\d{5}-\d{4} *$")


def _period(text: str) -> tuple[dt.date, dt.date]:
    """'December 11 - January 10, 2031' -> dates; the start lacks the year (year before the end's
    when its month is later)."""
    m = _PERIOD.search(text)
    if not m:
        raise M.ParseError("statement period not found")
    sm, sd, sy, em, ed, ey = m.groups()
    try:
        end = dt.date(int(ey), _MONTHS[em], int(ed))
        year = int(sy) if sy else end.year - (_MONTHS[sm] > _MONTHS[em])
        start = dt.date(year, _MONTHS[sm], int(sd))
    except ValueError:
        raise M.ParseError("bad statement period") from None
    if start > end:
        raise M.ParseError("bad statement period")
    return start, end


def _stmt_date(mmdd: str, end: dt.date) -> dt.date:
    """A statement MM/DD: the period-end year, or the year before when the month is later than
    the period-end month (December rows in a January statement)."""
    month, day = int(mmdd[:2]), int(mmdd[3:])
    try:
        return dt.date(end.year - (month > end.month), month, day)
    except ValueError:
        raise M.ParseError("bad transaction date") from None


def _mail_city(text: str) -> str | None:
    """'CITY ST' from the first-page mailing block (name line, street line, 'CITY ST 12345-6789'
    in the left column). Best effort; the street is never kept."""
    page = _lines(text.split("\f", 1)[0])
    for i in range(2, len(page)):
        m = _CITY.match(page[i])
        if m and page[i - 1][:40].strip() and page[i - 2][:40].strip():
            return f"{m.group(1)} {m.group(2)}"
    return None


def parse_estmt(path, rules) -> M.ParsedFile:
    """BofA credit-card statement PDF; raises NotMine for deposit-account statements."""
    return parse_estmt_text(_pdftotext(path), rules, Path(path).name)


def parse_estmt_text(text: str, rules: dict, file_name: str) -> M.ParsedFile:
    if sniff_pdf_text(text) != SRC_ESTMT:
        raise M.NotMine("not a BofA card statement")
    last4 = _only({m.group(1) for m in _CARD_NO.finditer(text)}, "statement account number")
    key = M.account_for_last4(rules, last4)
    if not key:
        raise M.ParseError("statement card is not in rules.toml")
    start, end = _period(text)
    prev = _money_after(text, "Previous Balance")
    new = _money_after(text, "New Balance Total")
    summary = {sec: _money_after(text, label) for sec, label in _SUMMARY_LABELS.items()}

    # transaction sections: a heading line opens one, its TOTAL ... FOR THIS PERIOD line closes it
    found: list[tuple[str, re.Match]] = []
    sums = dict.fromkeys(SECTIONS, 0)
    totals: dict[str, int] = {}
    cur, outside = None, 0
    for line in _lines(text):
        flat = _squash(line)
        if not flat:
            continue
        heading = _CONTINUED.sub("", flat)
        if heading in _HEADINGS:
            cur = _HEADINGS[heading]
            continue
        if m := _TOTAL.search(line):
            sec = _TOTAL_NAMES.get(_squash(m.group(1)))
            if sec is None:
                raise M.ParseError("unknown statement section")
            if sec in totals:
                raise M.ParseError("duplicate statement section total")
            totals[sec] = M.to_cents(m.group(2))
            cur = None
            continue
        if m := _TXN.match(line):
            if cur is None:
                outside += 1  # not inside a section: not a transaction (no total covers it)
                continue
            found.append((cur, m))
            sums[cur] += M.to_cents(m.group(6))
        # anything else (column headers, page headers, '12.34 EUR' / itinerary continuation
        # lines, the APR table, rewards, year-to-date totals) is not a transaction

    for sec in SECTIONS:
        if sec not in totals and any(s == sec for s, _ in found):
            raise M.ParseError("statement section total missing")
        if sums[sec] != totals.get(sec, 0):
            raise M.ParseError("statement section total mismatch")
        if summary[sec] != totals.get(sec, 0):
            raise M.ParseError("statement summary does not match the section totals")
    if prev + sum(summary.values()) != new:
        raise M.ParseError("previous balance plus activity does not equal the new balance")

    txns: list[M.RawTxn] = []
    for sec, m in found:
        tdate, pdate, desc, ref4, acct4, amount = m.groups()
        if acct4 and M.account_for_last4(rules, acct4) != key:
            raise M.ParseError("transaction card does not match the statement account")
        printed = M.to_cents(amount)
        posted = _stmt_date(pdate, end)
        if not start <= posted <= end:
            raise M.ParseError("transaction posted outside the statement period")
        if printed == 0:
            continue
        extra = {"section": sec}
        if ref4:
            extra["ref4"] = ref4
        txns.append(M.RawTxn(account=key, posted=posted.isoformat(), date=_stmt_date(tdate, end).isoformat(),
                             cents=-printed, desc_raw=M.mask_digits(_squash(desc)), source=SRC_ESTMT, extra=extra))

    closing = _date_after(text, "Statement Closing Date")
    promos = [_mdy(m.group(1)) for m in _PROMO.finditer(text)]
    stmt = M.Statement(
        account=key, last4=last4, period_start=start.isoformat(), period_end=end.isoformat(),
        closing_date=closing.isoformat(), due_date=_date_after(text, "Payment Due Date").isoformat(),
        prev_cents=prev, new_cents=new, payments_cents=summary["payments"], purchases_cents=summary["purchases"],
        fees_cents=summary["fees"], interest_cents=summary["interest"],
        min_due_cents=_money_after(text, "Total Minimum Payment Due"),
        credit_line_cents=_money_after(text, "Total Credit Line"),
        promo_end=min(promos).isoformat() if promos else None, mail_city=_mail_city(text))
    warnings = []
    if outside:
        warnings.append("transaction-like lines outside the statement sections were ignored")
    if closing != end:
        warnings.append("statement closing date differs from the period end")
    return M.ParsedFile(
        source=SRC_ESTMT, rank=M.RANK[SRC_ESTMT], accounts=[key],
        windows={key: (start.isoformat(), end.isoformat())}, txns=txns,
        balances=[M.Balance(key, (start - _DAY).isoformat(), -prev, "stmt_prev", SRC_ESTMT),
                  M.Balance(key, end.isoformat(), -new, "stmt_new", SRC_ESTMT)],
        statement=stmt, warnings=warnings, file_name=_original_name(file_name))


# --------------------------------------------------------- year-end summary
_YES_YEAR = re.compile(r"\b(\d{4})\s+year-end summary of credit card transactions")
_YES_LAST4 = re.compile(r"Account number ending\s+(\d{4})(?!\d)|credit card ending in\s+(\d{4})(?!\d)")
_YES_SPENT = re.compile(r"Total spent")
# date, description + location, amount (a credit ends in CR); left-column prose may precede it
_YES_ROW = re.compile(r"(?:^|\s{3,})(\d\d)/(\d\d)/(\d\d)\s+(.+?)\s+(-?[\d,]+\.\d\d)(CR)?\s*$")
_YES_HEADING = re.compile(r"([A-Za-z][A-Za-z0-9&/,.'()+ -]*?) \$[\d,]+\.\d\d")   # 'Hotels $12.34'


def _total_spent(lines: list[str]) -> int | None:
    """'Total spent' with its amount on the same line or, as -layout prints it, below the label
    on the next non-blank line."""
    for i, line in enumerate(lines):
        m = _YES_SPENT.search(line)
        if not m:
            continue
        if same := re.match(r"[ \t]+" + _MONEY, line[m.end():]):
            return M.to_cents(same.group(1))
        for below in lines[i + 1:i + 4]:
            if not below.strip():
                continue
            for a in re.finditer(_MONEY, below):
                if abs(a.start() - m.start()) <= 12:
                    return M.to_cents(a.group(1))
            break
    return None


def parse_yes(path, rules) -> M.ParsedFile:
    """BofA credit-card year-end summary PDF (YearEndSummary_*.pdf); the year comes from the text."""
    return parse_yes_text(_pdftotext(path), rules, Path(path).name)


def parse_yes_text(text: str, rules: dict, file_name: str) -> M.ParsedFile:
    if sniff_pdf_text(text) != SRC_YES:
        raise M.NotMine("not a BofA year-end summary")
    years = {int(y) for y in _YES_YEAR.findall(text)}
    year = _only(years, "summary year")
    last4 = _only({a or b for a, b in _YES_LAST4.findall(text)}, "summary account number")
    key = M.account_for_last4(rules, last4)
    if not key:
        raise M.ParseError("summary card is not in rules.toml")
    lines = _lines(text)
    spent = _total_spent(lines)
    if spent is None:
        raise M.ParseError("total spent not found")

    txns: list[M.RawTxn] = []
    net, category = 0, ""
    for line in lines:
        if m := _YES_ROW.search(line):
            mm, dd, yy, desc, amount, cr = m.groups()
            try:
                day = dt.date(2000 + int(yy), int(mm), int(dd))
            except ValueError:
                raise M.ParseError("bad transaction date") from None
            printed = -M.to_cents(amount) if cr else M.to_cents(amount)   # card perspective
            net += printed
            if printed:
                txns.append(M.RawTxn(account=key, posted=day.isoformat(), date=day.isoformat(), cents=-printed,
                                     desc_raw=M.mask_digits(_squash(desc)), source=SRC_YES,
                                     extra={"yes_category": category}))
            continue
        # a category heading ('Hotels $12.34') is the last column of its line; a lone '$12.34'
        # is a block subtotal and 'Continued' keeps the current category
        last = re.split(r"\s{3,}", line.strip())[-1]
        if h := _YES_HEADING.fullmatch(last):
            category = _squash(h.group(1))
    if net != spent:
        raise M.ParseError("year-end summary rows do not add up to the total spent")
    return M.ParsedFile(
        source=SRC_YES, rank=M.RANK[SRC_YES], accounts=[key],
        windows={key: (f"{year:04d}-01-01", f"{year:04d}-12-31")}, txns=txns,
        file_name=_original_name(file_name))
