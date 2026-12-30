from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from bib_checker.checker import audit_survey
from bib_checker.models import (
    NEEDS_REVIEW,
    SEV_CRITICAL,
    UPGRADE_AVAILABLE,
    VERIFIED,
    Candidate,
)


def _mock_hub_factory(tmp_path: Path):
    """Build a fake ProviderHub that never touches the network."""

    class FakeHub:
        openalex_api_key = ""
        s2_api_key = ""

        def __init__(self, _http) -> None:
            pass

        def batch_prefetch_arxiv(self, _ids):
            return {
                "2405.07960": [
                    Candidate(
                        source="arxiv",
                        title="AgentClinic: a multimodal agent benchmark",
                        authors=["Samuel Schmidgall", "Rojin Ziaei"],
                        year=2024,
                        venue="arXiv",
                        arxiv_id="2405.07960",
                        url="https://arxiv.org/abs/2405.07960",
                        is_preprint=True,
                        is_authoritative=True,
                    )
                ]
            }

        def batch_prefetch_s2(self, _entries):
            return {}

        def search_recent_acl_venues(self, _title, min_year=2024):
            return []

        def fetch_acl_anthology_by_id(self, acl_id):
            if acl_id == "2026.findings-emnlp.1210":
                return Candidate(
                    source="acl_anthology",
                    title="Medical Multi-Agent Systems",
                    authors=["Kai Chen", "Yang Gao"],
                    year=2026,
                    venue="Findings of the Association for Computational Linguistics: EMNLP 2026",
                    booktitle="Findings of the Association for Computational Linguistics: EMNLP 2026",
                    doi="10.18653/2026.findings-emnlp.1210",
                    acl_id=acl_id,
                    url=f"https://aclanthology.org/{acl_id}/",
                    is_preprint=False,
                    is_authoritative=True,
                    entry_type="inproceedings",
                )
            return None

        def fetch_crossref_by_doi(self, doi):
            if doi == "10.1000/retracted.1":
                return Candidate(
                    source="crossref",
                    title="Retracted Study Example",
                    authors=["Eve Mall"],
                    year=2024,
                    venue="Example Journal",
                    doi=doi,
                    is_preprint=False,
                    is_authoritative=True,
                )
            return None

        def fetch_openalex_by_arxiv(self, arxiv_id):
            if arxiv_id == "2405.07960":
                return Candidate(
                    source="openalex",
                    title="AgentClinic: a multimodal benchmark for clinical AI agents",
                    authors=["Samuel Schmidgall", "Rojin Ziaei", "Ji Woong Kim"],
                    year=2026,
                    venue="npj Digital Medicine",
                    journal="npj Digital Medicine",
                    volume="9",
                    number="1",
                    pages="499",
                    doi="10.1038/s41746-026-02674-7",
                    arxiv_id=arxiv_id,
                    url="https://doi.org/10.1038/s41746-026-02674-7",
                    is_preprint=False,
                    is_authoritative=True,
                    entry_type="article",
                )
            return None

        def fetch_openreview_by_id(self, _fid):
            raise RuntimeError("OpenReview /notes?id= returned HTTP 403")

        def search_openreview(self, title, include_v1_dblp=True, limit=8):
            if "ReAct" in title:
                return [
                    Candidate(
                        source="openreview",
                        title="ReAct: Synergizing Reasoning and Acting in Language Models",
                        authors=["Shunyu Yao", "Yuan Cao"],
                        year=2023,
                        venue="ICLR 2023",
                        openreview_id="WE_vluYUL-X",
                        url="https://openreview.net/forum?id=WE_vluYUL-X",
                        is_preprint=False,
                        is_authoritative=True,
                        editorial_status="accepted",
                    )
                ]
            return []

        def search_crossref(self, _title, first_author="", rows=6):
            return []

        def search_europepmc(self, _title, doi="", page_size=5):
            return []

        def fetch_direct_url_candidate(self, _url):
            return 200, None

        def fetch_editorial_notices_batch(self, dois):
            if "10.1000/retracted.1" in dois:
                return {"10.1000/retracted.1": {"kind": "retracted", "doi": "10.1000/retracted.2"}}
            return {}

    return FakeHub


def test_audit_survey_e2e_mocked(tmp_path: Path) -> None:
    bib = tmp_path / "refs.bib"
    bib.write_text(
        """
@inproceedings{ok_acl,
  title = {Medical Multi-Agent Systems},
  author = {Kai Chen and Yang Gao},
  booktitle = {Findings of the Association for Computational Linguistics: EMNLP 2026},
  year = {2026},
  doi = {10.18653/2026.findings-emnlp.1210},
  url = {https://aclanthology.org/2026.findings-emnlp.1210/}
}
@misc{upg_ax,
  title = {AgentClinic: a multimodal agent benchmark},
  author = {Samuel Schmidgall and Rojin Ziaei},
  year = {2024},
  howpublished = {arXiv preprint arXiv:2405.07960},
  url = {https://arxiv.org/abs/2405.07960}
}
@inproceedings{or_403,
  title = {ReAct: Synergizing Reasoning and Acting in Language Models},
  author = {Shunyu Yao and Yuan Cao},
  booktitle = {ICLR},
  year = {2023},
  url = {https://openreview.net/forum?id=WE_vluYUL-X}
}
@article{ret_paper,
  title = {Retracted Study Example},
  author = {Eve Mall},
  journal = {Example Journal},
  year = {2024},
  doi = {10.1000/retracted.1}
}
""",
        encoding="utf-8",
    )
    tex = tmp_path / "main.tex"
    tex.write_text(r"\citep{ok_acl, upg_ax, or_403, ret_paper}", encoding="utf-8")

    with patch("bib_checker.checker.ProviderHub", _mock_hub_factory(tmp_path)):
        report = audit_survey(
            target_name="demo",
            bib_files=[bib],
            tex_root=tex,
            cache_path=None,
            workers=2,
            use_recent_acl_index=False,
        )

    by_key = {r.key: r for r in report.results}
    assert by_key["ok_acl"].status == VERIFIED
    assert by_key["upg_ax"].status == UPGRADE_AVAILABLE
    assert by_key["upg_ax"].upgrade_candidate is not None
    assert by_key["upg_ax"].upgrade_candidate.venue == "npj Digital Medicine"
    # OpenReview 403 on /notes?id= must NOT trigger a false-positive openreview_not_found!
    assert by_key["or_403"].status == VERIFIED
    assert by_key["ret_paper"].status == NEEDS_REVIEW
    assert by_key["ret_paper"].severity == SEV_CRITICAL
