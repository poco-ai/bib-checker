from __future__ import annotations

from bib_checker.matching import (
    canonical_venue,
    compare_authors,
    decode_latex,
    pages_equal,
    title_exact_or_cosmetic,
    title_similarity,
    venues_compatible,
)


def test_decode_latex_and_titles() -> None:
    assert "Farber" in decode_latex(r"F{\"a}rber").replace("ä", "a")
    assert title_exact_or_cosmetic(
        "{LLM}-as-a-Judge: A Survey",
        "LLM as a Judge: A Survey",
    )
    assert not title_exact_or_cosmetic(
        "ARES: Automated Rubric Synthesis",
        "ARES: Multi-Agent Rubric Synthesis",
    )
    assert (
        title_similarity(
            "ARES: Automated Rubric Synthesis for Scalable LLM Reinforcement Learning",
            "ARES: Multi-Agent Rubric Synthesis for Scalable LLM Reinforcement Learning",
        )
        > 0.80
    )


def test_author_comparisons() -> None:
    # Exact match with mixed Last, First and First Last
    assert (
        compare_authors(
            "Karpukhin, Vladimir and Chen, Danqi",
            ["Vladimir Karpukhin", "Danqi Chen"],
        )["status"]
        == "match"
    )

    # Missing author caught
    res_miss = compare_authors(
        "Alice Smith and Bob Jones",
        ["Alice Smith", "Bob Jones", "Carol Lee"],
    )
    assert res_miss["status"] == "missing_authors"
    assert len(res_miss["missing_in_bib"]) == 1

    # Extra / wrong author caught (partial hallucination)
    res_extra = compare_authors(
        "Alice Smith and Fake Author and Bob Jones",
        ["Alice Smith", "Bob Jones"],
    )
    assert res_extra["status"] == "major_mismatch"
    assert any("Fake Author" in x for x in res_extra["extra_in_bib"])

    # First-author swap caught
    res_order = compare_authors(
        "Ruipeng Jia and Wen Wang",
        ["Wen Wang", "Ruipeng Jia"],
    )
    assert res_order["status"] == "major_mismatch"
    assert res_order["first_match"] is False

    # Truncated list with `and others`
    assert (
        compare_authors(
            "Alice Smith and others",
            ["Alice Smith", "Bob Jones", "Carol Lee"],
        )["status"]
        == "truncated_match"
    )

    # Minor spelling variant detected
    res_var = compare_authors(
        "Yunze Man and Zhidong Yu",
        ["Yunze Man", "Zhiding Yu"],
    )
    assert res_var["status"] == "spelling_variant"


def test_venues_and_tracks_strict() -> None:
    assert (
        canonical_venue("Findings of the Association for Computational Linguistics: EMNLP 2026")
        == "findings_emnlp"
    )
    assert canonical_venue("Proceedings of EMNLP 2026") == "emnlp"
    assert canonical_venue("Machine Learning for Health Symposium") == "ml4h"
    assert venues_compatible("Machine Learning for Health Symposium", "ML4H 2026 Poster")[0]
    assert not venues_compatible(
        "ACL 2025", "Findings of the Association for Computational Linguistics: ACL 2025"
    )[0]
    assert not venues_compatible("ICML 2026", "ICML 2026 Workshop AIWILD")[0]
    assert venues_compatible("NeurIPS", "NeurIPS 2024 Datasets and Benchmarks Track")[0]


def test_pages_normalization() -> None:
    assert pages_equal("123--145", "123-145")
    assert pages_equal("1234--56", "1234-1256")
    assert not pages_equal("33467--33476", "1-10")
