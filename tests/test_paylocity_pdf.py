"""Tests for the Paylocity earnings statement PDF importer."""
from datetime import date
from decimal import Decimal

import pytest
from beancount.core.data import Amount, Posting, Transaction, new_metadata
from beangulp.extract import DUPLICATE

from beancount_utils.importers import paylocity_pdf as mod


ACCOUNT = "Assets:US:Bank:Checking"

ACCOUNTS = {
    "Salary": "Income:US:Acme:Salary",
    "Bonus": "Income:US:Acme:Bonus",
    "FITW": "Expenses:Taxes:US:Federal",
    "MED": "Expenses:Taxes:US:Medicare",
    "SS": "Expenses:Taxes:US:SocialSecurity",
    "NC": "Expenses:Taxes:US:NC",
    "401K": "Assets:US:401k:Cash",
    "Dental": "Expenses:Insurance:Dental",
    "Medical": "Expenses:Insurance:Medical",
}

# Mirrors pdfplumber's text for a Paylocity statement: a direct deposit
# advice on top, then the earnings statement, whose two columns
# (Earnings/Taxes on the left, Deductions/Direct Deposits on the right)
# run together, and a time-off table with garbled overlapping labels.
STATEMENT = """\
===== Page 1/1 =====
ACME Corp
100 Main Street Direct Deposit Advice
Suite 200
Springfield, NC 28000 Check Date Voucher Number
November 30, 2026 10001
Direct Deposits Type Account Amount
DIRECT DEPOSIT VOUCHER First Example C ***0000 3,617.50
Bank, N.A
Total Direct Deposits 3,617.50
900001 1-01-A01 100001 10001 20001 900001
Non Negotiable - This is not a check - Non Negotiable
Jane Doe
1 Elm St
Anytown, NC 27000-0000
Non Negotiable - This is not a check - Non Negotiable
ACME Corp
Jane Doe Earnings Statement
Employee ID 100001 Fed Taxable Income 5,000.00 Check Date November 30, 2026 Voucher Number 10001
Location 1-01-A01 Fed Filing Status M+ $500 Period Beginning November 16, 2026 Net Pay 3,617.50
Salary $5,000.00 State Filing Status M-0 Period Ending November 30, 2026 Total Hours Worked 86.67
Earnings Rate Hours Amount YTD Deductions Amount YTD
Salary 57.6923 86.67 5,000.00 5,000.00
Gross Earnings 86.67 5,000.00 5,000.00 No Deductions
Taxes Amount YTD
Direct Deposits TypeAccount Amount
FITW 800.00 800.00
First Example Bank, N.A. C ***0000 3,617.50
MED 72.50 72.50
Total Direct Deposits 3,617.50
NC 200.00 200.00
SS 310.00 310.00 Available Plan Year
Taxes 1,382.50 1,382.50 Time Off To Use Used
Floating 0.00 0.00
HPaoildid Taiyme 0.00 0.00
OVfofl uFnutleletir 8.00 0.00
Time Off
IMPORTANT: PLEASE READ
ACME Corp | 100 Main Street Suite 200 Springfield, NC 28000
"""

# Same statement with deductions in the right column: they share lines
# with the earnings rows and spill past them onto the taxes header.
WITH_DEDUCTIONS = (
    STATEMENT
    .replace(
        "Salary 57.6923 86.67 5,000.00 5,000.00\n"
        "Gross Earnings 86.67 5,000.00 5,000.00 No Deductions\n"
        "Taxes Amount YTD\n",
        "Salary 57.6923 86.67 5,000.00 5,000.00 401K 425.00 9,350.00\n"
        "Bonus 1,000.00 Dental 12.50 275.00\n"
        "Gross Earnings 86.67 5,000.00 5,000.00 Medical 80.00 1,760.00\n"
        "Taxes Amount YTD Deductions 517.50 11,385.00\n",
    )
    .replace("3,617.50", "3,100.00")
)


@pytest.fixture
def text(monkeypatch):
    holder = {"text": STATEMENT}
    monkeypatch.setattr(mod, "pdf_to_text", lambda path: holder["text"])
    return holder


@pytest.fixture
def importer():
    return mod.Importer(account=ACCOUNT, accounts=dict(ACCOUNTS), employer="ACME")


@pytest.fixture
def txn(importer, text):
    (entry,) = importer.extract("paystub.pdf", [])
    return entry


def units(txn):
    return {p.account: p.units.number for p in txn.postings}


@pytest.mark.parametrize("token, expected", [
    ("5,000.00", Decimal("5000.00")),
    ("$5,000.00", Decimal("5000.00")),
    ("1,234,567.89", Decimal("1234567.89")),
    ("57.6923", Decimal("57.6923")),
    ("-12.50", Decimal("-12.50")),
    ("0.00", Decimal("0.00")),
    ("$500", None),
    ("2026", None),
    ("1-01-A01", None),
    ("***0000", None),
    ("1,23.00", None),
])
def test_parse_number(token, expected):
    assert mod.parse_number(token) == expected


def test_segments_split_run_together_columns():
    segments = mod.parse_segments("Salary 57.6923 86.67 5,000.00 5,000.00 401K 425.00 9,350.00")
    assert [(s.label, s.amounts) for s in segments] == [
        ("Salary", [Decimal("57.6923"), Decimal("86.67"), Decimal("5000.00"), Decimal("5000.00")]),
        ("401K", [Decimal("425.00"), Decimal("9350.00")]),
    ]


def test_transaction_header(txn):
    assert txn.date == date(2026, 11, 30)
    assert txn.payee == "ACME Corp"
    assert txn.narration == "Paycheck 2026-11-16 to 2026-11-30"
    assert txn.meta["voucher"] == "10001"
    assert txn.flag == "*"


def test_payee_option(text):
    importer = mod.Importer(ACCOUNT, dict(ACCOUNTS), payee="Acme")
    (txn,) = importer.extract("paystub.pdf", [])
    assert txn.payee == "Acme"


def test_postings(txn):
    assert units(txn) == {
        "Income:US:Acme:Salary": Decimal("-5000.00"),
        "Expenses:Taxes:US:Federal": Decimal("800.00"),
        "Expenses:Taxes:US:Medicare": Decimal("72.50"),
        "Expenses:Taxes:US:NC": Decimal("200.00"),
        "Expenses:Taxes:US:SocialSecurity": Decimal("310.00"),
        ACCOUNT: Decimal("3617.50"),
    }
    assert sum(p.units.number for p in txn.postings) == 0


def test_deductions_in_right_column(importer, text):
    text["text"] = WITH_DEDUCTIONS
    statement = mod.parse_statement(WITH_DEDUCTIONS)
    assert statement["earnings"] == [
        ("Salary", Decimal("5000.00")),
        ("Bonus", Decimal("0")),  # year to date only
    ]
    assert statement["deductions"] == [
        ("401K", Decimal("425.00")),
        ("Dental", Decimal("12.50")),
        ("Medical", Decimal("80.00")),
    ]
    (txn,) = importer.extract("paystub.pdf", [])
    got = units(txn)
    assert got["Assets:US:401k:Cash"] == Decimal("425.00")
    assert got[ACCOUNT] == Decimal("3100.00")
    assert "Income:US:Acme:Bonus" not in got
    assert sum(p.units.number for p in txn.postings) == 0


def test_mapped_deposit_account(text):
    label = "First Example Bank, N.A. C ***0000"
    importer = mod.Importer(ACCOUNT, {**ACCOUNTS, label: "Assets:US:Other:Checking"})
    (txn,) = importer.extract("paystub.pdf", [])
    assert units(txn)["Assets:US:Other:Checking"] == Decimal("3617.50")


def test_unmapped_line_is_rejected(text):
    accounts = {k: v for k, v in ACCOUNTS.items() if k != "MED"}
    with pytest.raises(ValueError, match="MED"):
        mod.Importer(ACCOUNT, accounts).extract("paystub.pdf", [])


@pytest.mark.parametrize("old, new, match", [
    pytest.param("Salary 57.6923 86.67 5,000.00", "Salary 57.6923 86.67 4,900.00",
                 "gross earnings", id="earnings"),
    pytest.param("MED 72.50", "MED 70.50", "net pay", id="taxes"),
    pytest.param("***0000 3,617.50\nMED", "***0000 4,400.00\nMED", "net pay", id="deposits"),
])
def test_unreconciled_statement_is_rejected(importer, text, old, new, match):
    assert old in STATEMENT
    text["text"] = STATEMENT.replace(old, new)
    with pytest.raises(ValueError, match=match):
        importer.extract("paystub.pdf", [])


@pytest.mark.parametrize("old, new, expected", [
    pytest.param("", "", True, id="match"),
    pytest.param("ACME", "Other Employer", False, id="other-employer"),
    pytest.param("Gross Earnings", "Gross Pay", False, id="other-document"),
])
def test_identify(monkeypatch, importer, text, old, new, expected):
    monkeypatch.setattr(mod.mimetypes, "guess_type", lambda path: ("application/pdf", None))
    text["text"] = STATEMENT.replace(old, new) if old else STATEMENT
    assert importer.identify("paystub.pdf") is expected


def test_identify_without_employer(monkeypatch, text):
    monkeypatch.setattr(mod.mimetypes, "guess_type", lambda path: ("application/pdf", None))
    assert mod.Importer(ACCOUNT, ACCOUNTS).identify("paystub.pdf")


def test_date_is_check_date(importer, text):
    assert importer.date("paystub.pdf") == date(2026, 11, 30)


def test_deduplicate_matches_bank_deposit(importer, txn):
    deposit = Transaction(
        new_metadata("ledger.beancount", 1), date(2026, 11, 30), "*",
        "ACME CORP", "Payroll", frozenset(), frozenset(),
        [Posting(ACCOUNT, Amount(Decimal("3617.50"), "USD"), None, None, None, None)],
    )
    entries = [txn]
    importer.deduplicate(entries, [deposit])
    assert DUPLICATE in entries[0].meta


@pytest.mark.parametrize("prefix", ["", "\n  \n", "===== Page 1/1 =====\n"])
def test_parse_employer_skips_blank_and_marker_lines(prefix):
    assert mod.parse_employer(prefix + "ACME Corp\n100 Main") == "ACME Corp"
