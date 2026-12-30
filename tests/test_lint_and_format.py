from __future__ import annotations

from bib_checker.lint import find_duplicates, is_uncheckable, lint_entry
from bib_checker.models import SEV_CRITICAL, SEV_MAJOR, BibEntry
from bib_checker.rebiber_format import format_bibtex_entry, protect_title_acronyms


def test_lint_checks() -> None:
    bad = BibEntry(
        key="bad1",
        entry_type="inproceedings",
        fields={
            "title": "A Study on LLM and RAG",
            "doi": "not-a-doi",
            "author": "Alice and others",
        },
    )
    codes = {i.code for i in lint_entry(bad)}
    assert "missing_year" in codes
    assert "missing_booktitle" in codes
    assert "bad_doi" in codes
    assert "truncated_authors" in codes
    assert "unbraced_acronyms" in codes

    # Uncheckable software/web entry
    web = BibEntry(
        key="site1",
        entry_type="misc",
        fields={"title": "Project Page", "url": "https://example.org/project"},
    )
    assert is_uncheckable(web)


def test_duplicate_detection() -> None:
    e1 = BibEntry(
        key="k1",
        entry_type="article",
        fields={"title": "Unique Paper Title One Here"},
        source_file="a.bib",
        line_number=1,
    )
    e2 = BibEntry(
        key="k1",
        entry_type="article",
        fields={"title": "Completely Different Paper Title"},
        source_file="a.bib",
        line_number=10,
    )
    e3 = BibEntry(
        key="k2",
        entry_type="article",
        fields={"title": "Unique Paper Title One Here"},
        source_file="a.bib",
        line_number=20,
    )
    dup_keys, dup_papers = find_duplicates([e1, e2, e3])
    assert len(dup_keys) == 1
    assert dup_keys[0]["severity"] == SEV_CRITICAL
    assert len(dup_papers) == 1
    assert dup_papers[0]["keys"] == ["k1", "k2"]


def test_protect_title_acronyms_and_format() -> None:
    out = protect_title_acronyms("Survey of LLM and RAG with {RLHF} for QA")
    assert out == "Survey of {LLM} and {RAG} with {RLHF} for {QA}"
    formatted = format_bibtex_entry(
        "demo",
        "inproceedings",
        {"title": "Survey of LLM", "author": "Alice Smith", "year": "2026"},
        protect_titles=True,
    )
    assert "title = {Survey of {LLM}}" in formatted
    assert formatted.startswith("@inproceedings{demo,")
    assert formatted.endswith("}")
    # Ensure SEV_MAJOR imported cleanly for future assertions
    assert SEV_MAJOR == "major"
