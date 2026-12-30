"""Offline structural, syntax, duplicate, and LaTeX-citation lint checks."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from .matching import is_truncation_marker, normalize_text, split_authors
from .models import SEV_CRITICAL, SEV_INFO, SEV_MAJOR, SEV_MINOR, BibEntry, LintIssue

_DOI_SYNTAX_RE = re.compile(r"^10\.\d{4,9}/\S+$", re.IGNORECASE)
_NEEDS_AUTHOR_YEAR = {"article", "inproceedings", "conference", "incollection", "inbook", "book"}
_UNINDEXED_TYPES = {
    "phdthesis",
    "mastersthesis",
    "thesis",
    "techreport",
    "report",
    "manual",
    "unpublished",
    "patent",
    "standard",
    "software",
    "dataset",
    "booklet",
}
_WEB_TYPES = {"misc", "online", "electronic", "www", "webpage"}

# Common AI/NLP acronyms that lose capitalization when BibTeX lowercases titles
_COMMON_ACRONYMS = (
    "LLM",
    "LLMs",
    "VLM",
    "VLMs",
    "MLLM",
    "MLLMs",
    "NLP",
    "RL",
    "RLHF",
    "RLAIF",
    "DPO",
    "PPO",
    "GRPO",
    "SFT",
    "CoT",
    "RAG",
    "QA",
    "IR",
    "AI",
    "ML",
    "DL",
    "GPT",
    "BERT",
    "LoRA",
    "QLoRA",
    "API",
    "EMNLP",
    "ACL",
    "NAACL",
    "EACL",
    "ICLR",
    "ICML",
    "NeurIPS",
    "CVPR",
    "ICCV",
    "ECCV",
    "AAAI",
    "TMLR",
    "EHR",
    "ICU",
    "CT",
    "MRI",
    "ECG",
    "EEG",
    "DNA",
    "RNA",
    "USMLE",
    "PubMed",
    "MedQA",
    "MedMCQA",
    "MIMIC",
    "HIPAA",
    "FDA",
    "GPU",
    "TPU",
    "PRM",
    "ORM",
    "GRM",
    "DPO",
    "KTO",
    "IPO",
    "RM",
    "RMs",
    "HITL",
    "SQL",
    "JSON",
    "PDF",
    "OCR",
    "CLIP",
)


def is_uncheckable(entry: BibEntry) -> bool:
    """True when an entry is a non-paper resource (webpage, software, report, thesis) with no paper ID/venue."""
    if entry.doi or entry.arxiv_id or entry.acl_id or entry.openreview_id or entry.pmid:
        return False
    if entry.get("journal").strip() or entry.get("booktitle").strip():
        return False
    blob = " ".join(
        entry.get(f)
        for f in ("howpublished", "note", "publisher", "eprint", "archiveprefix", "url")
    )
    if re.search(
        r"arxiv|preprint|doi\.org|aclanthology\.org|openreview\.net|proceedings\.",
        blob,
        re.IGNORECASE,
    ):
        return False
    if entry.entry_type in _UNINDEXED_TYPES:
        return True
    return entry.entry_type in _WEB_TYPES and bool(
        entry.url or entry.get("url").strip() or entry.get("howpublished").strip()
    )


def lint_entry(entry: BibEntry) -> list[LintIssue]:
    issues: list[LintIssue] = []
    if not entry.key:
        issues.append(LintIssue("missing_key", SEV_CRITICAL, "Entry has no citation key."))
    if entry.unparsed:
        issues.append(
            LintIssue(
                "unparsed_content", SEV_MAJOR, f"Unparsed BibTeX syntax near: {entry.unparsed!r}"
            )
        )
    if not entry.title.strip():
        issues.append(LintIssue("missing_title", SEV_MAJOR, "Missing title field.", "title"))
    if entry.entry_type in _NEEDS_AUTHOR_YEAR:
        if not entry.author_raw.strip():
            issues.append(
                LintIssue("missing_author", SEV_MAJOR, "Missing author/editor field.", "author")
            )
        if not entry.year.strip():
            issues.append(LintIssue("missing_year", SEV_MAJOR, "Missing year field.", "year"))
        elif not re.search(r"\b(19|20)\d{2}\b", entry.year):
            issues.append(
                LintIssue("bad_year", SEV_MAJOR, f"Invalid year value: {entry.year!r}", "year")
            )
    if entry.entry_type == "inproceedings" and not entry.get("booktitle").strip():
        issues.append(
            LintIssue(
                "missing_booktitle",
                SEV_MINOR,
                "@inproceedings entry is missing booktitle.",
                "booktitle",
            )
        )
    if entry.entry_type == "article" and not entry.get("journal").strip():
        issues.append(
            LintIssue("missing_journal", SEV_MINOR, "@article entry is missing journal.", "journal")
        )

    raw_doi = entry.get("doi").strip()
    if raw_doi:
        clean = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", raw_doi, flags=re.IGNORECASE).strip()
        clean = re.sub(r"^doi:\s*", "", clean, flags=re.IGNORECASE).strip()
        if not _DOI_SYNTAX_RE.match(clean):
            issues.append(LintIssue("bad_doi", SEV_MAJOR, f"Malformed DOI: {raw_doi!r}", "doi"))
        elif clean.lower().startswith("10.48550/arxiv"):
            issues.append(
                LintIssue(
                    "arxiv_doi_in_doi",
                    SEV_INFO,
                    f"arXiv DataCite DOI placed in doi field ({raw_doi}); fine for preprints, check if published.",
                    "doi",
                )
            )

    # Truncated authors check
    # (Note: exact ACL DOI format, with or without /v1/, is verified directly against aclanthology.org/{id}.bib
    #  because EMNLP 2026 dropped /v1/ while earlier venues used /v1/.)
    authors = split_authors(entry.author_raw)
    if any(is_truncation_marker(a) for a in authors):
        issues.append(
            LintIssue(
                "truncated_authors",
                SEV_MINOR,
                f"Author list is truncated with 'and others'/'et al.' ({len(authors) - 1} named authors listed).",
                "author",
            )
        )

    # Check unbalanced braces in key fields
    for fname in ("title", "author", "booktitle", "journal"):
        val = entry.get(fname)
        if not val:
            continue
        depth = 0
        i = 0
        while i < len(val):
            if val[i] == "\\":
                i += 2
                continue
            if val[i] == "{":
                depth += 1
            elif val[i] == "}":
                depth -= 1
            i += 1
        if depth != 0:
            issues.append(
                LintIssue(
                    "unbalanced_braces", SEV_MAJOR, f"Unbalanced braces in field '{fname}'.", fname
                )
            )

    # Check unbraced acronyms in title (rebiber feature!) — INFO only, never blocks
    raw_title = entry.title
    if raw_title and not (raw_title.startswith("{") and raw_title.endswith("}")):
        unbraced = _find_unbraced_acronyms(raw_title)
        if unbraced:
            issues.append(
                LintIssue(
                    "unbraced_acronyms",
                    SEV_INFO,
                    f"Title acronyms may be lowercased by BibTeX style: {', '.join(unbraced)}",
                    "title",
                )
            )

    return issues


def _find_unbraced_acronyms(title: str) -> list[str]:
    # Strip braced substrings (depth >= 1) and inspect only top-level words
    top_chars: list[str] = []
    depth = 0
    i = 0
    while i < len(title):
        ch = title[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
        elif depth == 0:
            top_chars.append(ch)
        i += 1
    top = "".join(top_chars)
    found = []
    for acr in _COMMON_ACRONYMS:
        if re.search(rf"\b{re.escape(acr)}\b", top):
            found.append(acr)
    return sorted(set(found))


def find_duplicates(entries: list[BibEntry]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (duplicate_key_issues, duplicate_paper_groups)."""
    by_key: dict[str, list[BibEntry]] = defaultdict(list)
    for e in entries:
        if e.key:
            by_key[e.key.lower()].append(e)

    dup_key_issues: list[dict[str, Any]] = []
    for lk, group in by_key.items():
        if len(group) > 1:
            titles = {normalize_text(g.title) for g in group}
            dup_key_issues.append(
                {
                    "key_lower": lk,
                    "keys": [g.key for g in group],
                    "locations": [f"{g.source_file}:{g.line_number}" for g in group],
                    "titles": [g.title for g in group],
                    "same_paper": len(titles) == 1,
                    "severity": SEV_MAJOR if len(titles) == 1 else SEV_CRITICAL,
                }
            )

    # Duplicate papers across different keys (by exact normalized title, DOI, arXiv ID, ACL ID)
    by_title: dict[str, list[BibEntry]] = defaultdict(list)
    by_doi: dict[str, list[BibEntry]] = defaultdict(list)
    by_arxiv: dict[str, list[BibEntry]] = defaultdict(list)
    for e in entries:
        nt = normalize_text(e.title)
        if len(nt) >= 15:
            by_title[nt].append(e)
        if e.doi:
            by_doi[e.doi.lower()].append(e)
        if e.arxiv_id:
            by_arxiv[e.arxiv_id.lower()].append(e)

    seen_sets: set[tuple[str, ...]] = set()
    dup_papers: list[dict[str, Any]] = []
    for reason, mapping in (
        ("same_title", by_title),
        ("same_doi", by_doi),
        ("same_arxiv", by_arxiv),
    ):
        for ident, group in mapping.items():
            distinct_keys = sorted({g.key for g in group})
            if len(distinct_keys) > 1:
                sig = tuple(distinct_keys)
                if sig in seen_sets:
                    continue
                seen_sets.add(sig)
                dup_papers.append(
                    {
                        "reason": reason,
                        "identifier": ident,
                        "keys": distinct_keys,
                        "locations": [f"{g.key} ({g.source_file}:{g.line_number})" for g in group],
                        "titles": [g.title for g in group],
                    }
                )

    return dup_key_issues, dup_papers
