"""ab-312: fingerprint -> match -> read -> balance check, as one decision."""

from uuid import uuid4

from app.parsers.profiles.fingerprint import fingerprint_pdf
from app.services.statement_profiles import read_with_profiles
from tests.statement_pdfs import Layout, build, sample_rows

OWN, OTHER = uuid4(), uuid4()
PROFILE = {
    "date_format": "%d/%m/%Y",
    "table": {
        "columns": [
            {"role": "date", "header": "Date"},
            {"role": "description", "header": "Details"},
            {"role": "money_in", "header": "Money In"},
            {"role": "money_out", "header": "Money Out"},
            {"role": "balance", "header": "Balance"},
        ],
        "column_bounds": "header_gaps",
        "end_markers": ["End of statement"],
    },
}
GOOD = build(sample_rows(6))


def candidate(content=GOOD, institution=OWN, *, name="Own Bank", profile=PROFILE):
    return {
        "id": uuid4(),
        "institution_id": institution,
        "institution_name": name,
        "fingerprint": fingerprint_pdf(content).to_text(),
        "profile": profile,
        "version": 1,
        "usage_count": 0,
        "last_check_passed_at": None,
    }


def test_a_matching_profile_that_passes_the_check_reads_the_file():
    c = candidate()
    result = read_with_profiles(GOOD, institution_id=OWN, currency="KES", candidates=[c])
    assert result.profile_id == c["id"]
    assert len(result.transactions) == 6
    assert result.failure is None
    assert result.fingerprint == c["fingerprint"]


def test_no_candidates_still_gives_the_fingerprint():
    result = read_with_profiles(GOOD, institution_id=OWN, currency="KES", candidates=[])
    assert result.transactions is None and result.profile_id is None
    assert result.fingerprint == fingerprint_pdf(GOOD).to_text()


def test_a_matched_profile_whose_check_fails_reports_why():
    bad = build([*sample_rows(3), ["05/10/2026", "Odd", "", "10.00", "5.00"]])
    result = read_with_profiles(bad, institution_id=OWN, currency="KES", candidates=[candidate()])
    assert result.transactions is None
    assert result.matched_profile_id is not None
    assert "balance" in result.failure.lower()


def test_another_institutions_profile_is_never_used():
    result = read_with_profiles(GOOD, institution_id=OWN, currency="KES", candidates=[candidate(institution=OTHER)])
    assert result.transactions is None
    assert result.wrong_institution == "Own Bank"


def test_a_profile_that_no_longer_validates_is_skipped():
    broken = candidate(profile={"date_format": "%d"})
    result = read_with_profiles(GOOD, institution_id=OWN, currency="KES", candidates=[broken])
    assert result.transactions is None and result.failure is not None


def test_a_file_that_isnt_a_pdf_has_no_fingerprint_and_no_read():
    result = read_with_profiles(b"a,b\n", institution_id=OWN, currency="KES", candidates=[candidate()])
    assert result.fingerprint is None and result.transactions is None and result.failure is None


def test_a_reader_crash_is_a_failure_not_an_exception(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr("app.services.statement_profiles.read_best_grouping", boom)
    result = read_with_profiles(GOOD, institution_id=OWN, currency="KES", candidates=[candidate()])
    assert result.transactions is None and result.failure is not None


def test_another_layout_of_the_same_bank_doesnt_match():
    other = build(sample_rows(4), Layout(headers=["Posted", "Narrative", "Credit", "Debit", "Running"]))
    result = read_with_profiles(other, institution_id=OWN, currency="KES", candidates=[candidate()])
    assert result.matched_profile_id is None and result.transactions is None


def test_a_stored_layout_reads_text_printed_above_each_date():
    """ab-333: the layout matched, but its rows' text sits above each date
    line - read with the grouping that gives every row its own text."""
    rows = sample_rows(30)
    pdf = build(rows, Layout(text_position="above"))
    result = read_with_profiles(pdf, institution_id=OWN, currency="KES", candidates=[candidate(pdf)])
    assert result.transactions is not None and len(result.transactions) == 30
    assert [t["description"] for t in result.transactions] == [r[1] for r in rows]


def _old_candidate(**kwargs):
    # An old reader's fingerprint for the layout now in PROFILE.
    return {**candidate(**kwargs), "fingerprint": '{"v":0}'}


def test_changed_fingerprint_tries_only_compatible_layouts_on_the_full_pdf():
    from unittest.mock import patch
    from app.services import statement_profiles as svc

    rows = sample_rows(9)
    content = build(rows, Layout(rows_per_page=3))
    wrong = {**PROFILE, "date_format": "%Y-%m-%d"}
    winner = _old_candidate()
    with patch.object(svc, "read_best_grouping", wraps=svc.read_best_grouping) as full:
        result = read_with_profiles(content, institution_id=OWN, currency="KES",
                                    candidates=[_old_candidate(profile=wrong), winner])
    assert result.profile_id == winner["id"]
    assert result.previous_fingerprint == winner["fingerprint"]
    assert len(result.transactions) == len(rows)
    assert full.call_count == 1


def test_late_balance_failure_never_uses_or_restamps_the_sample():
    rows = sample_rows(9)
    rows[-1][-1] = "12.34"
    content = build(rows, Layout(rows_per_page=3))
    result = read_with_profiles(content, institution_id=OWN, currency="KES", candidates=[_old_candidate()])
    assert result.profile_id is None and result.transactions is None
    assert result.previous_fingerprint is None


def test_incompatible_layout_only_extracts_words_from_the_first_two_pages(monkeypatch):
    from pdfplumber.page import Page

    content = build(sample_rows(12), Layout(rows_per_page=3))
    extracted = []
    original = Page.extract_words

    def extract(page, *args, **kwargs):
        extracted.append(page.page_number)
        return original(page, *args, **kwargs)

    monkeypatch.setattr(Page, "extract_words", extract)
    result = read_with_profiles(content, institution_id=OWN, currency="KES",
                                candidates=[_old_candidate(profile={**PROFILE, "date_format": "%Y-%m-%d"})])
    assert result.profile_id is None
    assert set(extracted) == {1, 2}


def test_total_at_end_of_statement_can_verify_a_partially_sampled_layout():
    rows = sample_rows(4)
    layout = Layout(rows_per_page=1, post_rows=[["", "Total", "220.00", "240.00", "980.00"]])
    # This candidate can read the preview rows, but looks for the wrong total.
    wrong = _old_candidate(profile={**PROFILE, "balance_check": "totals",
                                    "totals": {"source": "table_row", "label": "Total activity"}})
    valid = _old_candidate(profile={**PROFILE, "balance_check": "totals",
                                    "totals": {"source": "table_row", "label": "Total"}})
    result = read_with_profiles(build(rows, layout), institution_id=OWN, currency="KES", candidates=[wrong, valid])
    assert result.profile_id == valid["id"]
    assert len(result.transactions) == 4
