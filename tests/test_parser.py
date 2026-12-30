from __future__ import annotations

from pathlib import Path

from bib_checker.parser import (
    extract_arxiv_from_text,
    find_citation_keys,
    normalize_doi,
    parse_bib_file,
    parse_paperlinks_tex,
)


def test_parse_bib_macros_comments_and_duplicates(tmp_path: Path) -> None:
    bib = tmp_path / "refs.bib"
    bib.write_text(
        """
@string{acl = {Proceedings of ACL}}
% @article{commented_out, title={Ignored}}
@inproceedings{dupkey,
  title = {First {LLM} Paper},
  author = {Alice Smith and Bob Jones},
  booktitle = acl # { 2025},
  year = 2025,
  month = jan,
  doi = {https://doi.org/10.18653/v1/2025.acl-long.1},
}
@inproceedings{dupkey,
  title = {Second Different Paper},
  author = {Carol Lee},
  booktitle = {EMNLP},
  year = {2025},
  url = {https://aclanthology.org/2025.emnlp-main.42/},
}
@article{preprint1,
  title = {Preprint Test},
  author = {Dana Kim},
  journal = {arXiv preprint arXiv:2504.12328v2},
  doi = {10.48550/arXiv.2504.12328},
  year = {2025},
}
""",
        encoding="utf-8",
    )
    entries, warnings = parse_bib_file(bib)
    assert warnings == []
    assert [e.key for e in entries] == ["dupkey", "dupkey", "preprint1"]
    assert entries[0].get("booktitle") == "Proceedings of ACL 2025"
    assert entries[0].get("month") == "January"
    assert entries[0].doi == "10.18653/v1/2025.acl-long.1"
    assert entries[0].acl_id == "2025.acl-long.1"
    assert entries[1].acl_id == "2025.emnlp-main.42"
    # arXiv DOI is normalized as arxiv_id, not venue doi
    assert entries[2].doi == ""
    assert entries[2].arxiv_id == "2504.12328"
    assert entries[2].arxiv_version == "v2"


def test_parse_identifiers_helpers() -> None:
    assert normalize_doi("https://dx.doi.org/10.1000/XYZ.1.") == "10.1000/xyz.1"
    assert extract_arxiv_from_text("arXiv:2405.07960v3") == ("2405.07960", "v3")
    assert extract_arxiv_from_text("cs/0112017 arXiv") == ("cs/0112017", "")
    assert extract_arxiv_from_text("2405.07960", needs_marker=True) == ("", "")


def test_recursive_latex_citations_ignore_comments_and_verbatim(tmp_path: Path) -> None:
    sec = tmp_path / "sec"
    sec.mkdir()
    (sec / "intro.tex").write_text(
        r"""
Real cite \citep[see][]{alpha, beta}.
% Commented \cite{fake_comment}
\begin{verbatim}
\cite{fake_verbatim}
\end{verbatim}
Inline \verb|\citet{fake_verb}| and real \citet{gamma}.
""",
        encoding="utf-8",
    )
    main = tmp_path / "main.tex"
    main.write_text(r"\input{sec/intro}" + "\n" + r"\nocite{delta}", encoding="utf-8")
    keys, visited = find_citation_keys(main)
    assert keys == {"alpha", "beta", "gamma", "delta"}
    assert len(visited) == 2


def test_parse_paperlinks_tex(tmp_path: Path) -> None:
    p = tmp_path / "paperlinks.tex"
    p.write_text(
        r"\expandafter\def\csname urlR01\endcsname{https://aclanthology.org/2020.emnlp-main.550/}",
        encoding="utf-8",
    )
    assert parse_paperlinks_tex(p) == {"R01": "https://aclanthology.org/2020.emnlp-main.550/"}
