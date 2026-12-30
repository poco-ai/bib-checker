"""Data models for BibTeX entries, candidates, diffs, and audit reports."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# Entry verification statuses
VERIFIED = "verified"
UPGRADE_AVAILABLE = "upgrade_available"
NEEDS_REVIEW = "needs_review"
LIKELY_HALLUCINATION = "likely_hallucination"
UNCONFIRMED = "unconfirmed"
UNCHECKABLE = "uncheckable"

# Field / issue severities
SEV_CRITICAL = "critical"  # Retracted, fabricated, wrong ID pointing to different paper, rejected cited as accepted
SEV_MAJOR = "major"  # Substantive mismatch: author/year/venue/track/title/DOI/pages mismatch
SEV_UPGRADE = (
    "upgrade"  # Preprint (arXiv/Preprints.org/medRxiv) has peer-reviewed official publication
)
SEV_MINOR = "minor"  # Formatting, missing optional metadata, accent/casing, minor punctuation diff
SEV_ENRICHMENT = (
    "enrichment"  # Official source has extra info (DOI, pages, volume, full author list)
)
SEV_INFO = "info"  # Non-blocking notes (e.g., uncited entry, arXiv later version available)


@dataclass
class BibEntry:
    key: str
    entry_type: str
    fields: dict[str, str] = field(default_factory=dict)
    source_file: str = ""
    line_number: int = 0
    raw_text: str = ""
    unparsed: str = ""
    # Normalized extracted identifiers
    doi: str = ""
    arxiv_id: str = ""
    arxiv_version: str = ""
    acl_id: str = ""
    openreview_id: str = ""
    url: str = ""
    pmid: str = ""
    # Citation tracking relative to .tex
    cited: bool = True

    def get(self, name: str, default: str = "") -> str:
        return self.fields.get(name.lower(), default)

    @property
    def title(self) -> str:
        return self.get("title")

    @property
    def author_raw(self) -> str:
        return self.get("author") or self.get("editor")

    @property
    def year(self) -> str:
        return self.get("year") or self.get("date")

    @property
    def venue(self) -> str:
        return self.get("booktitle") or self.get("journal") or self.get("venue")

    @property
    def pages(self) -> str:
        return self.get("pages")

    @property
    def volume(self) -> str:
        return self.get("volume")

    @property
    def number(self) -> str:
        return self.get("number")

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "entry_type": self.entry_type,
            "source_file": self.source_file,
            "line_number": self.line_number,
            "fields": dict(self.fields),
            "doi": self.doi,
            "arxiv_id": self.arxiv_id,
            "arxiv_version": self.arxiv_version,
            "acl_id": self.acl_id,
            "openreview_id": self.openreview_id,
            "url": self.url,
            "cited": self.cited,
        }


@dataclass
class Candidate:
    source: str
    title: str = ""
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    venue: str = ""
    booktitle: str = ""
    journal: str = ""
    pages: str = ""
    volume: str = ""
    number: str = ""
    publisher: str = ""
    doi: str = ""
    arxiv_id: str = ""
    arxiv_version: str = ""
    acl_id: str = ""
    openreview_id: str = ""
    url: str = ""
    identifier: str = ""
    is_preprint: bool = False
    is_authoritative: bool = False
    editorial_status: str = ""  # "", "accepted", "rejected", "withdrawn", "desk_rejected", "workshop", "retracted", "concern"
    entry_type: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        # Keep raw compact for reports
        raw = d.get("raw") or {}
        compact = {}
        for k in (
            "arxiv_journal_ref",
            "arxiv_comment",
            "arxiv_doi",
            "arxiv_version_count",
            "openreview_venue",
            "openreview_venueid",
            "crossref_type",
            "updated_by",
            "rebiber_key",
            "http_status",
            "authors_truncated",
            "total_authors",
            "v1_title",
            "v1_authors",
        ):
            if k in raw:
                compact[k] = raw[k]
        d["raw"] = compact
        return d


@dataclass
class LintIssue:
    code: str
    severity: str
    message: str
    field: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FieldIssue:
    field: str
    severity: str
    code: str
    bibtex_value: str
    retrieved_value: str
    source: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EntryAuditResult:
    key: str
    entry_type: str
    source_file: str
    line_number: int
    cited: bool
    status: str
    severity: str  # highest severity among issues ("ok", info, minor, enrichment, upgrade, major, critical)
    confidence: float
    summary: str
    reasons: list[str] = field(default_factory=list)
    lint_issues: list[LintIssue] = field(default_factory=list)
    field_issues: list[FieldIssue] = field(default_factory=list)
    upgrade_candidate: Candidate | None = None
    best_match: Candidate | None = None
    candidates: list[Candidate] = field(default_factory=list)
    sources_checked: list[str] = field(default_factory=list)
    source_errors: dict[str, str] = field(default_factory=dict)
    editorial_notice: dict[str, Any] | None = None
    suggested_bibtex: str = ""
    original_fields: dict[str, str] = field(default_factory=dict)
    ids: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "entry_type": self.entry_type,
            "source_file": self.source_file,
            "line_number": self.line_number,
            "cited": self.cited,
            "status": self.status,
            "severity": self.severity,
            "confidence": round(self.confidence, 3),
            "summary": self.summary,
            "reasons": self.reasons,
            "lint_issues": [x.to_dict() for x in self.lint_issues],
            "field_issues": [x.to_dict() for x in self.field_issues],
            "upgrade_candidate": self.upgrade_candidate.to_dict()
            if self.upgrade_candidate
            else None,
            "best_match": self.best_match.to_dict() if self.best_match else None,
            "candidates": [c.to_dict() for c in self.candidates[:5]],
            "sources_checked": self.sources_checked,
            "source_errors": self.source_errors,
            "editorial_notice": self.editorial_notice,
            "suggested_bibtex": self.suggested_bibtex,
            "original_fields": self.original_fields,
            "ids": self.ids,
        }


@dataclass
class AuditReport:
    target_name: str
    bib_files: list[str]
    tex_root: str
    total_entries: int
    cited_entries_count: int
    missing_cite_keys: list[str]
    uncited_keys: list[str]
    duplicate_key_issues: list[dict[str, Any]]
    duplicate_paper_groups: list[dict[str, Any]]
    results: list[EntryAuditResult]
    generated_at: str
    rebiber_db_loaded: int = 0
    stats: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_name": self.target_name,
            "bib_files": self.bib_files,
            "tex_root": self.tex_root,
            "generated_at": self.generated_at,
            "rebiber_db_loaded": self.rebiber_db_loaded,
            "total_entries": self.total_entries,
            "cited_entries_count": self.cited_entries_count,
            "missing_cite_keys": self.missing_cite_keys,
            "uncited_keys": self.uncited_keys,
            "duplicate_key_issues": self.duplicate_key_issues,
            "duplicate_paper_groups": self.duplicate_paper_groups,
            "stats": self.stats,
            "results": [r.to_dict() for r in self.results],
        }
