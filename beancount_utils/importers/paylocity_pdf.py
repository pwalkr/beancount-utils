"""
Extract a paycheck transaction from a Paylocity earnings statement PDF.

    Importer(
        account="Assets:US:Bank:Checking",   # where net pay is deposited
        accounts={                           # statement line -> account
            "Salary": "Income:US:Employer:Salary",
            "FITW": "Expenses:Taxes:US:Federal",
            "MED": "Expenses:Taxes:US:Medicare",
            "SS": "Expenses:Taxes:US:SocialSecurity",
            "NC": "Expenses:Taxes:US:NC",
        },
        employer="ACME Corp",                # optional, for identify()
    )

Text is pulled with pdfplumber's ``extract_text``.  The statement lays
out two columns, Earnings then Taxes on the left and Deductions then
Direct Deposits on the right, and pdfplumber runs them together: a line
may hold a left row, a right row, or both.  Each line is split into
label/amount segments; while a left section is open, a segment at the
start of the line belongs to it and the rest to the right column.  A
lone segment is told apart by its amounts: deposits print one amount,
taxes and deductions print the amount and year to date.

The importer emits one transaction, dated on the check date, with a
posting for every earnings, tax, deduction and deposit line that has an
amount this period:
  - Earnings post the negated amount (Income is negative).
  - Taxes, deductions and deposits post the amount.
  - Deposit lines (e.g. "First Example Bank, N.A. C ***1234") post to
    ``account`` unless mapped in ``accounts``.

The payee is the statement's first line, the employer's name (e.g.
"ACME Corp"), unless ``payee`` is given.

Every other line with an amount this period must be mapped; an unmapped
one fails extraction so a new deduction is never silently dropped.
Earnings are reconciled against gross earnings, gross earnings less
taxes and deductions against net pay, and deposits against net pay.
"""
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

import pdfplumber

from beancount.core.data import Amount, Posting, Transaction, new_metadata
import beangulp
from beangulp import mimetypes

from beancount_utils.deduplicate import mark_duplicate_entries


DATE = r"[A-Z][a-z]+ \d{1,2}, \d{4}"
CHECK_DATE_RE = re.compile(rf"Check Date\s+({DATE})")
PERIOD_BEGIN_RE = re.compile(rf"Period Beginning\s+({DATE})")
PERIOD_END_RE = re.compile(rf"Period Ending\s+({DATE})")
VOUCHER_RE = re.compile(r"Voucher Number\s+(\d+)")
NET_PAY_RE = re.compile(r"Net Pay\s+\$?([\d,]+\.\d{2})")

# A number: amounts, rates and hours all print a decimal point.
NUMBER_RE = re.compile(r"^(-)?\$?(\d{1,3}(?:,\d{3})+|\d+)\.(\d+)$")

EARNINGS_HEADER_RE = re.compile(r"^Earnings\b.*\bAmount YTD\b")
DEDUCTIONS_HEADER_RE = re.compile(r"\bDeductions Amount YTD\b")
TAXES_HEADER_RE = re.compile(r"Taxes Amount YTD\b")
DEPOSITS_HEADER_RE = re.compile(r"Direct Deposits\s+Type\s*Account\s+Amount\b")
NO_DEDUCTIONS_RE = re.compile(r"\bNo Deductions\b")

GROSS_LABELS = {"Gross Earnings"}
TAXES_TOTAL_LABELS = {"Taxes", "Total Taxes"}
DEDUCTIONS_TOTAL_LABELS = {"Deductions", "Total Deductions"}
DEPOSITS_TOTAL_LABELS = {"Total Direct Deposits"}


@dataclass
class Segment:
    """A label and the numbers printed after it on one line."""
    label: str
    amounts: list[Decimal]


def parse_number(token: str) -> Decimal | None:
    m = NUMBER_RE.match(token)
    if not m:
        return None
    minus, whole, frac = m.groups()
    return Decimal(f"{minus or ''}{whole.replace(',', '')}.{frac}")


def parse_segments(line: str) -> list[Segment]:
    """Split a line into label/number segments.

    "Salary 57.6923 86.67 5,000.00 5,000.00 401K 300.00 900.00" ->
    [Segment("Salary", [57.6923, 86.67, 5000.00, 5000.00]),
     Segment("401K", [300.00, 900.00])]

    Numbers without a label before them are dropped.
    """
    segments: list[Segment] = []
    label: list[str] = []
    amounts: list[Decimal] = []
    for token in line.split():
        number = parse_number(token)
        if number is not None:
            amounts.append(number)
            continue
        if amounts:
            if label:
                segments.append(Segment(" ".join(label), amounts))
            label, amounts = [], []
        label.append(token)
    if label and amounts:
        segments.append(Segment(" ".join(label), amounts))
    return segments


def current_earning(segment: Segment) -> Decimal:
    """This period's amount from an earnings line.

    These end with amount and year to date, optionally after rate and
    hours; a lone amount is year to date only.
    """
    if len(segment.amounts) >= 2:
        return segment.amounts[-2]
    return Decimal(0)


def parse_date(s: str) -> date:
    return datetime.strptime(s, "%B %d, %Y").date()


def parse_check_date(text: str) -> date:
    m = CHECK_DATE_RE.search(text)
    if not m:
        raise ValueError("Could not find check date in PDF")
    return parse_date(m.group(1))


def parse_employer(text: str) -> str | None:
    """The statement's first line, which names the employer."""
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("====="):
            return line
    return None


def parse_statement(text: str) -> dict:
    """Parse the earnings statement into its sections.

    Returns {employer, check_date, period, voucher, earnings, gross, taxes,
    deductions, deposits, net_pay}.  Line items are (label, current
    amount) pairs.
    """
    begin = PERIOD_BEGIN_RE.search(text)
    end = PERIOD_END_RE.search(text)
    voucher = VOUCHER_RE.search(text)
    net_pay = NET_PAY_RE.search(text)
    if not net_pay:
        raise ValueError("Could not find net pay in PDF")
    out: dict = {
        "check_date": parse_check_date(text),
        "period": (
            parse_date(begin.group(1)) if begin else None,
            parse_date(end.group(1)) if end else None,
        ),
        "employer": parse_employer(text),
        "voucher": voucher.group(1) if voucher else None,
        "net_pay": Decimal(net_pay.group(1).replace(",", "")),
        "earnings": [],
        "taxes": [],
        "deductions": [],
        "deposits": [],
    }

    left = None   # 'earnings' | 'taxes' | None
    right = None  # 'deductions' | 'deposits' | None
    started = False
    for line in text.splitlines():
        stripped = line.strip()
        if EARNINGS_HEADER_RE.search(stripped):
            started = True
            left = "earnings"
            if DEDUCTIONS_HEADER_RE.search(stripped):
                right = "deductions"
            continue
        if not started:
            continue

        # Right-column headers share lines with left-column rows; cut
        # them out so their words don't run into a neighbouring label.
        leads = True
        if m := TAXES_HEADER_RE.match(stripped):
            left = "taxes"
            stripped = stripped[m.end():].strip()
            leads = False
        if m := DEPOSITS_HEADER_RE.search(stripped):
            right = "deposits"
            leads = leads and m.start() > 0
            stripped = stripped[:m.start()].strip()
        if m := NO_DEDUCTIONS_RE.search(stripped):
            if right == "deductions":
                right = None
            stripped = stripped[:m.start()].strip()

        segments = parse_segments(stripped)
        if not segments:
            continue
        leads = leads and stripped.startswith(segments[0].label)
        for i, segment in enumerate(segments):
            in_left = i == 0 and leads and left is not None
            if in_left and right == "deposits" and len(segments) == 1:
                # A lone row: deposits print one amount, taxes two.
                in_left = len(segment.amounts) != 1
            if in_left:
                left = _left_segment(out, left, segment)
            elif right:
                right = _right_segment(out, right, segment)

    if "gross" not in out:
        raise ValueError("Could not find gross earnings in PDF")
    return out


def _left_segment(out: dict, section: str, segment: Segment) -> str | None:
    """Record a left-column segment; return the section still open."""
    if section == "earnings":
        if segment.label in GROSS_LABELS:
            out["gross"] = current_earning(segment)
            return None
        out["earnings"].append((segment.label, current_earning(segment)))
        return section
    if segment.label in TAXES_TOTAL_LABELS:
        return None
    out["taxes"].append((segment.label, segment.amounts[0]))
    return section


def _right_segment(out: dict, section: str, segment: Segment) -> str | None:
    """Record a right-column segment; return the section still open."""
    if section == "deductions":
        if segment.label in DEDUCTIONS_TOTAL_LABELS:
            return None
        out["deductions"].append((segment.label, segment.amounts[0]))
        return section
    if segment.label in DEPOSITS_TOTAL_LABELS:
        return None
    out["deposits"].append((segment.label, segment.amounts[0]))
    return section


def reconcile(statement: dict) -> None:
    """Check the parsed lines add up to the statement's totals."""
    def total(*sections):
        return sum(
            (amount for s in sections for _, amount in statement[s]), Decimal(0)
        )

    checks = [
        ("Earnings", total("earnings"), "gross earnings", statement["gross"]),
        ("Gross earnings less taxes and deductions",
         statement["gross"] - total("taxes", "deductions"),
         "net pay", statement["net_pay"]),
        ("Direct deposits", total("deposits"), "net pay", statement["net_pay"]),
    ]
    for what, got, name, expected in checks:
        if got != expected:
            raise ValueError(
                f"{what} total {got} but the statement's {name} is {expected}"
            )


def pdf_to_text(filepath: str) -> str:
    with pdfplumber.open(filepath) as pdf:
        return "\n".join(p.extract_text() or "" for p in pdf.pages)


class Importer(beangulp.Importer):
    """An importer for Paylocity earnings statement PDFs."""

    def __init__(
        self,
        account: str,
        accounts: dict[str, str],
        employer: str | None = None,
        payee: str | None = None,
        currency: str = "USD",
        flag: str = "*",
    ):
        self._account = account
        self.accounts = accounts
        self.employer = employer
        self.payee = payee
        self.currency = currency
        self.flag = flag

    def identify(self, filepath):
        mimetype, _ = mimetypes.guess_type(filepath)
        if mimetype != "application/pdf":
            return False
        text = pdf_to_text(filepath)
        if self.employer and self.employer not in text:
            return False
        return all(
            s in text
            for s in ("Earnings Statement", "Voucher Number", "Gross Earnings")
        )

    def account(self, filepath):
        return self._account

    def date(self, filepath):
        return parse_check_date(pdf_to_text(filepath))

    def extract(self, filepath, existing):
        statement = parse_statement(pdf_to_text(filepath))
        reconcile(statement)

        postings = []
        unmapped = []
        lines = [
            *((label, -amount, False) for label, amount in statement["earnings"]),
            *((label, amount, False) for label, amount in statement["taxes"]),
            *((label, amount, False) for label, amount in statement["deductions"]),
            *((label, amount, True) for label, amount in statement["deposits"]),
        ]
        for label, number, deposit in lines:
            if not number:
                continue
            account = self.accounts.get(label)
            if account is None and deposit:
                account = self._account
            if account is None:
                unmapped.append(label)
                continue
            postings.append(
                Posting(account, Amount(number, self.currency), None, None, None, None)
            )
        if unmapped:
            raise ValueError(
                f"No account for paystub lines {unmapped} in {filepath}; "
                "add them to `accounts`"
            )

        start, end = statement["period"]
        narration = "Paycheck"
        if start and end:
            narration = f"Paycheck {start} to {end}"
        meta = new_metadata(filepath, 0)
        if statement["voucher"]:
            meta["voucher"] = statement["voucher"]
        return [Transaction(
            meta=meta,
            date=statement["check_date"],
            flag=self.flag,
            payee=self.payee or statement["employer"],
            narration=narration,
            tags=frozenset(),
            links=frozenset(),
            postings=postings,
        )]

    def deduplicate(self, entries, existing):
        # Match on the deposit, so a paycheck already imported from the
        # bank statement is flagged as well as a re-imported paystub.
        mark_duplicate_entries(entries, existing, self._account)
