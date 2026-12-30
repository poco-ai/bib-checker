"""Report generators: Markdown, JSON (full & issues-only), and CSV."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from .models import (
    LIKELY_HALLUCINATION,
    NEEDS_REVIEW,
    SEV_CRITICAL,
    SEV_MAJOR,
    SEV_UPGRADE,
    UNCONFIRMED,
    UPGRADE_AVAILABLE,
    VERIFIED,
    AuditReport,
    EntryAuditResult,
)


def write_reports(report: AuditReport, out_dir: str | Path) -> dict[str, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = report.target_name

    full_json = out / f"{stem}_full.json"
    issues_json = out / f"{stem}_issues.json"
    csv_path = out / f"{stem}_summary.csv"
    md_path = out / f"{stem}_report.md"

    full_json.write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )

    issues_only = [
        r.to_dict()
        for r in report.results
        if r.status in (LIKELY_HALLUCINATION, NEEDS_REVIEW, UPGRADE_AVAILABLE, UNCONFIRMED)
        or r.severity in (SEV_CRITICAL, SEV_MAJOR, SEV_UPGRADE)
    ]
    issues_payload = {
        "target_name": report.target_name,
        "generated_at": report.generated_at,
        "stats": report.stats,
        "missing_cite_keys": report.missing_cite_keys,
        "uncited_keys": report.uncited_keys,
        "duplicate_key_issues": report.duplicate_key_issues,
        "duplicate_paper_groups": report.duplicate_paper_groups,
        "issues_count": len(issues_only),
        "issues": issues_only,
    }
    issues_json.write_text(
        json.dumps(issues_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    with csv_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "key",
                "source_file",
                "line",
                "cited",
                "status",
                "severity",
                "confidence",
                "summary",
                "sources_checked",
                "bib_title",
                "bib_year",
                "bib_venue",
                "bib_doi",
                "bib_arxiv",
                "upgrade_venue",
                "upgrade_year",
                "upgrade_url",
            ]
        )
        for r in report.results:
            upg = r.upgrade_candidate
            w.writerow(
                [
                    r.key,
                    r.source_file,
                    r.line_number,
                    r.cited,
                    r.status,
                    r.severity,
                    r.confidence,
                    r.summary,
                    ",".join(r.sources_checked),
                    r.original_fields.get("title", ""),
                    r.original_fields.get("year", ""),
                    r.original_fields.get("booktitle") or r.original_fields.get("journal", ""),
                    r.ids.get("doi", ""),
                    r.ids.get("arxiv_id", ""),
                    (upg.venue or upg.booktitle or upg.journal) if upg else "",
                    upg.year if upg else "",
                    upg.url if upg else "",
                ]
            )

    md_path.write_text(render_markdown(report), encoding="utf-8")
    return {
        "full_json": full_json,
        "issues_json": issues_json,
        "csv": csv_path,
        "markdown": md_path,
    }


def render_markdown(report: AuditReport) -> str:
    s = report.stats
    lines: list[str] = [
        f"# BibTeX Audit Report: {report.target_name}",
        "",
        f"- Generated at: `{report.generated_at}`",
        f"- Bib files: {', '.join(f'`{b}`' for b in report.bib_files)}",
        f"- TeX root: `{report.tex_root or 'N/A'}`",
        f"- rebiber local DB entries: `{report.rebiber_db_loaded:,}`",
        "",
        "## Summary",
        "",
        "| Metric | Count |",
        "|---|---|",
        f"| Total BibTeX entries | {report.total_entries} |",
        f"| Cited in TeX | {report.cited_entries_count} |",
        f"| Missing cite keys (in TeX, missing from .bib) | {len(report.missing_cite_keys)} |",
        f"| Uncited entries (in .bib, unused in TeX) | {len(report.uncited_keys)} |",
        f"| Duplicate keys | {len(report.duplicate_key_issues)} |",
        f"| Duplicate paper groups | {len(report.duplicate_paper_groups)} |",
        f"| Verified (`verified`) | {s.get(VERIFIED, 0)} |",
        f"| Preprint -> Published Upgrade (`upgrade_available`) | {s.get(UPGRADE_AVAILABLE, 0)} |",
        f"| Needs Review (`needs_review`) | {s.get(NEEDS_REVIEW, 0)} |",
        f"| Likely Hallucination (`likely_hallucination`) | {s.get(LIKELY_HALLUCINATION, 0)} |",
        f"| Unconfirmed (`unconfirmed`) | {s.get(UNCONFIRMED, 0)} |",
        f"| Non-paper / Uncheckable (`uncheckable`) | {s.get('uncheckable', 0)} |",
        "",
    ]

    if report.missing_cite_keys:
        lines += [
            "## Missing Cite Keys",
            "",
            ", ".join(f"`{k}`" for k in report.missing_cite_keys),
            "",
        ]
    if report.duplicate_key_issues:
        lines += ["## Duplicate Keys", ""]
        for d in report.duplicate_key_issues:
            tag = "SAME PAPER" if d["same_paper"] else "DIFFERENT PAPERS (CRITICAL)"
            lines.append(f"- **{tag}**: `{d['keys']}` at {', '.join(d['locations'])}")
        lines.append("")
    if report.duplicate_paper_groups:
        lines += ["## Duplicate Papers Across Different Keys", ""]
        for g in report.duplicate_paper_groups:
            lines.append(
                f"- `{g['reason']}` ({g['identifier']}): {', '.join(f'`{k}`' for k in g['keys'])} — {g['titles'][0]}"
            )
        lines.append("")
    if report.uncited_keys:
        lines += [
            f"## Uncited Keys ({len(report.uncited_keys)})",
            "",
            ", ".join(f"`{k}`" for k in report.uncited_keys),
            "",
        ]

    sections = [
        (
            "Likely Hallucination / Critical Issues",
            [
                r
                for r in report.results
                if r.status == LIKELY_HALLUCINATION or r.severity == SEV_CRITICAL
            ],
        ),
        (
            "Needs Review (Field / Venue / Author / Year / DOI / Pages / Link Issues)",
            [r for r in report.results if r.status == NEEDS_REVIEW and r.severity != SEV_CRITICAL],
        ),
        (
            "Preprint -> Published Version Upgrades Available",
            [r for r in report.results if r.status == UPGRADE_AVAILABLE],
        ),
        (
            "Unconfirmed (Requires Manual / Browser Verification)",
            [r for r in report.results if r.status == UNCONFIRMED],
        ),
    ]
    for title, items in sections:
        if not items:
            continue
        lines += [f"## {title} ({len(items)})", ""]
        for r in items:
            lines.extend(_format_entry_md(r))
        lines.append("")

    # Also summarize minor/enrichment counts for verified items
    minor_only = [
        r
        for r in report.results
        if r.status == VERIFIED
        and (r.field_issues or any(li.severity != "info" for li in r.lint_issues))
    ]
    if minor_only:
        lines += [f"## Verified Entries with Minor / Enrichment Notes ({len(minor_only)})", ""]
        for r in minor_only:
            notes = [x.message for x in r.field_issues] + [
                x.message for x in r.lint_issues if x.severity != "info"
            ]
            lines.append(f"- `{r.key}` (L{r.line_number}): " + "; ".join(notes))
        lines.append("")

    return "\n".join(lines)


def _format_entry_md(r: EntryAuditResult) -> list[str]:
    out = [
        f"### `{r.key}` ({r.entry_type}, `{Path(r.source_file).name}:{r.line_number}`, cited={r.cited}, status=`{r.status}`, severity=`{r.severity}`)",
        f"- **Title**: {r.original_fields.get('title', '')}",
        f"- **Summary**: {r.summary}",
    ]
    if r.field_issues:
        out.append("- **Field diffs**:")
        for fi in r.field_issues:
            out.append(f"  - `[{fi.severity}]` **{fi.field}** ({fi.source}): {fi.message}")
            if fi.bibtex_value or fi.retrieved_value:
                out.append(f"    - Bib: `{fi.bibtex_value[:240]}`")
                out.append(f"    - Retrieved: `{fi.retrieved_value[:240]}`")
    if r.lint_issues:
        non_info = [li for li in r.lint_issues if li.severity != "info"]
        if non_info:
            out.append(
                "- **Lint issues**: "
                + "; ".join(f"`[{li.severity}]` {li.message}" for li in non_info)
            )
    if r.upgrade_candidate:
        u = r.upgrade_candidate
        out.append(
            f"- **Upgrade candidate** (`{u.source}`): *{u.title}* — {u.venue or u.booktitle or u.journal} ({u.year}) DOI:`{u.doi}` URL:{u.url}"
        )
    if r.best_match:
        b = r.best_match
        out.append(
            f"- **Matched record** (`{b.source}`): {b.venue or b.booktitle or b.journal} ({b.year}) URL:{b.url}"
        )
    if r.source_errors:
        out.append(f"- **Source errors**: `{r.source_errors}`")
    if r.suggested_bibtex:
        out.extend(["```bibtex", r.suggested_bibtex, "```"])
    out.append("")
    return out
