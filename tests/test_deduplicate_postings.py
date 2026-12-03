"""Tests for posting matching in :mod:`beancount_utils.deduplicate`."""

import datetime
from decimal import Decimal

import pytest

from beancount.core.data import Amount, Posting, Transaction
from beangulp.extract import DUPLICATE

from beancount_utils.deduplicate import extract_out_of_place, mark_duplicate_entries, match_postings, wrap_postings

ACCOUNT = "Liabilities:Card"
ID_KEY = "simplefin_id"
BASE_DATE = datetime.date(2026, 10, 5)


def make_txn(number, *, id=None, days=0, account=ACCOUNT):
    """Build a one-posting ``Transaction`` with fresh, mutable meta."""
    meta = {ID_KEY: id} if id is not None else {}
    posting = Posting(account, Amount(Decimal(number), "USD"), None, None, None, meta)
    date = BASE_DATE + datetime.timedelta(days=days)
    return Transaction({"filename": "test", "lineno": 0}, date, "*", "Payee", "", frozenset(), frozenset(), [posting])


def duplicate_of(entry):
    return entry.meta.get(DUPLICATE)


# --- mark_duplicate_entries ----------------------------------------------


@pytest.mark.parametrize(
    "incoming, existing, matched",
    [
        pytest.param(make_txn("-5", id="a"), make_txn("-5", id="a"), True, id="same-id"),
        pytest.param(make_txn("-5", id="a"), make_txn("-5", id="b"), False, id="different-id-same-amount"),
        pytest.param(make_txn("-5", id="a"), make_txn("-7", id="a", days=10), True, id="same-id-ignores-amount-and-window"),
        pytest.param(make_txn("-5", id="a"), make_txn("-5"), True, id="existing-without-id-falls-back"),
        pytest.param(make_txn("-5", id="a"), make_txn("-7"), False, id="fallback-still-checks-amount"),
    ],
)
def test_id_matching(incoming, existing, matched):
    mark_duplicate_entries([incoming], [existing], ACCOUNT, id_key=ID_KEY)
    assert (duplicate_of(incoming) is existing) is matched


def test_ids_ignored_without_id_key():
    incoming, existing = make_txn("-5", id="a"), make_txn("-5", id="b")
    mark_duplicate_entries([incoming], [existing], ACCOUNT)
    assert duplicate_of(incoming) is existing


def test_exact_id_match_wins_over_earlier_fuzzy_candidate():
    """A same-amount entry without an id must not steal the real match."""
    incoming = make_txn("-5", id="a")
    no_id, with_id = make_txn("-5"), make_txn("-5", id="a", days=1)
    mark_duplicate_entries([incoming], [no_id, with_id], ACCOUNT, id_key=ID_KEY)
    assert duplicate_of(incoming) is with_id


def test_repeated_amounts_pair_by_id():
    incoming = [make_txn("-5", id="a"), make_txn("-5", id="b")]
    existing = [make_txn("-5", id="b"), make_txn("-5", id="a")]
    mark_duplicate_entries(incoming, existing, ACCOUNT, id_key=ID_KEY)
    assert [duplicate_of(e) for e in incoming] == [existing[1], existing[0]]


# --- auto-balanced postings -----------------------------------------------


CASH = "Assets:Cash"


def with_auto_posting(entry, *auto_accounts):
    """Add postings without units, as a source_account decoration does."""
    for account in auto_accounts:
        entry.postings.append(Posting(account, None, None, None, None, None))
    return entry


def test_matches_auto_balanced_posting():
    """A transfer first extracted from the other account in the same run."""
    existing = with_auto_posting(make_txn("6832.17", id="card", account="Liabilities:Card"), CASH)
    incoming = make_txn("-6832.17", id="cash", account=CASH)
    mark_duplicate_entries([incoming], [existing], CASH, id_key=ID_KEY)
    assert duplicate_of(incoming) is existing


@pytest.mark.parametrize(
    "existing",
    [
        pytest.param(with_auto_posting(make_txn("6832.17", account="Liabilities:Card"), CASH, "Expenses:Other"),
                     id="two-auto-postings"),
        pytest.param(with_auto_posting(make_txn("6832.17", account="Liabilities:Card"), "Expenses:Other"),
                     id="auto-posting-elsewhere"),
    ],
)
def test_no_match_without_single_inferable_posting(existing):
    incoming = make_txn("-6832.17", account=CASH)
    mark_duplicate_entries([incoming], [existing], CASH)
    assert duplicate_of(incoming) is None


def test_inferred_amount_must_agree():
    existing = with_auto_posting(make_txn("6832.17", account="Liabilities:Card"), CASH)
    incoming = make_txn("-100.00", account=CASH)
    mark_duplicate_entries([incoming], [existing], CASH)
    assert duplicate_of(incoming) is None


# --- extract_out_of_place -------------------------------------------------


def test_out_of_place_flags_unknown_id_with_same_amount():
    """An existing entry with a stale id is out of place even if amounts agree."""
    incoming = [make_txn("-5", id="a")]
    existing = [make_txn("-5", id="stale")]
    out = extract_out_of_place(existing, incoming, ACCOUNT, id_key=ID_KEY)
    assert len(out) == 1
    assert "OUT_OF_PLACE" in out[0].tags
    assert out[0].postings[0].flag == "!"


def test_out_of_place_id_match_wins_over_earlier_id_less_posting():
    """An id-less ledger entry listed first must not take the id'd entry's match."""
    no_id, with_id = make_txn("-5"), make_txn("-5", id="a")
    out = extract_out_of_place([no_id, with_id], [make_txn("-5", id="a")], ACCOUNT, id_key=ID_KEY)
    assert len(out) == 1
    assert ID_KEY not in out[0].postings[0].meta


def test_each_posting_matched_once():
    incoming = [make_txn("-5", id="a"), make_txn("-5")]
    existing = [make_txn("-5", id="a"), make_txn("-5")]
    pairs = list(match_postings(wrap_postings(incoming, ACCOUNT, ID_KEY),
                                wrap_postings(existing, ACCOUNT, ID_KEY),
                                datetime.timedelta(days=2)))
    assert len(pairs) == 2
    assert len({id(p) for p, _ in pairs}) == 2
    assert len({id(c) for _, c in pairs}) == 2


def test_out_of_place_accepts_matching_id():
    incoming = [make_txn("-5", id="a")]
    existing = [make_txn("-5", id="a")]
    assert extract_out_of_place(existing, incoming, ACCOUNT, id_key=ID_KEY) == []


@pytest.mark.parametrize("start_day, end_day, flagged", [
    pytest.param(None, None, False, id="defaults-to-imported-dates"),
    pytest.param(-3, 3, True, id="explicit-period-widens-range"),
])
def test_out_of_place_period(start_day, end_day, flagged):
    """A ledger entry on a period day with no imported row is only seen within the period."""
    incoming = [make_txn("-5")]
    extra = make_txn("-9", days=2)
    kwargs = {}
    if start_day is not None:
        kwargs = {"start": BASE_DATE + datetime.timedelta(days=start_day),
                  "end": BASE_DATE + datetime.timedelta(days=end_day)}
    out = extract_out_of_place([extra], incoming, ACCOUNT, **kwargs)
    assert bool(out) is flagged


def test_out_of_place_default_range_ignores_order():
    incoming = [make_txn("-5", days=4), make_txn("-6")]
    out = extract_out_of_place([make_txn("-9", days=2)], incoming, ACCOUNT)
    assert len(out) == 1


def test_out_of_place_reports_entry_with_one_stray_posting():
    """A transfer booked twice: one entry holds a matched and a stray posting."""
    def entry(day, *numbers):
        postings = [Posting(ACCOUNT, Amount(Decimal(n), "USD"), None, None, None, {}) for n in numbers]
        return Transaction({"filename": "ledger", "lineno": 0}, BASE_DATE + datetime.timedelta(days=day),
                           "*", "", "", frozenset(), frozenset(), postings)

    incoming = [make_txn("618.55", days=2), make_txn("-618.55", days=4)]
    combined = entry(0, "618.55", "-618.55")  # deposit + transfer out, dated early
    transfer = entry(6, "-618.55")            # the same transfer out, booked again
    out = extract_out_of_place([combined, transfer], incoming, ACCOUNT,
                               start=BASE_DATE, end=BASE_DATE + datetime.timedelta(days=6))
    assert len(out) == 1
    assert [p.flag for p in out[0].postings] == [None, "!"]


@pytest.mark.parametrize("ledger_account, flagged", [
    pytest.param(ACCOUNT + ":Sub", True, id="sub-account"),
    pytest.param(ACCOUNT + "Other", False, id="sibling-with-shared-prefix"),
])
def test_out_of_place_covers_sub_accounts(ledger_account, flagged):
    """Importers like Kraken post to per-asset sub-accounts of the account they pass."""
    incoming = [make_txn("-5", account=ACCOUNT + ":Sub"), make_txn("-6", days=4, account=ACCOUNT + ":Sub")]
    extra = make_txn("-9", days=2, account=ledger_account)
    out = extract_out_of_place([extra], incoming, ACCOUNT)
    assert bool(out) is flagged
