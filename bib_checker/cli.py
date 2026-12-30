"""Command-line interface for bib-checker."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__
from .checker import audit_survey
from .lint import find_duplicates, lint_entry
from .models import LIKELY_HALLUCINATION, SEV_CRITICAL, SEV_MAJOR
from .parser import find_citation_keys, parse_bib_files
from .rebiber_index import RebiberIndex
from .report import write_reports


def _default_cache_dir() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "bib-checker"


def _load_dotenv(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def _load_env_files(explicit_env: str | None) -> None:
    if explicit_env:
        _load_dotenv(Path(explicit_env))
        return
    _load_dotenv(Path.cwd() / ".env")
    _load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def _derive_name(bib_files: list[str]) -> str:
    first = Path(bib_files[0])
    return first.stem or "references"


def _run_lint(args: argparse.Namespace) -> int:
    entries, parse_warnings = parse_bib_files(args.bib)
    dup_key_issues, dup_paper_groups = find_duplicates(entries)

    missing_keys: list[str] = []
    uncited_keys: list[str] = []
    if args.tex:
        cited_keys, _visited = find_citation_keys(args.tex)
        if "*" not in cited_keys:
            bib_keys = {e.key for e in entries if e.key}
            bib_lower = {k.lower() for k in bib_keys}
            cited_lower = {k.lower() for k in cited_keys}
            missing_keys = sorted(
                k
                for k in cited_keys
                if k != "*" and k not in bib_keys and k.lower() not in bib_lower
            )
            uncited_keys = sorted(
                e.key for e in entries if e.key and e.key.lower() not in cited_lower
            )

    crit_count = 0
    major_count = 0
    entry_notes: list[str] = []

    for w in parse_warnings:
        major_count += 1
        entry_notes.append(f"  [major] {w['key']} ({w['file']}:{w['line']}): {w['message']}")

    for d in dup_key_issues:
        sev = d["severity"]
        if sev == SEV_CRITICAL:
            crit_count += 1
        else:
            major_count += 1
        entry_notes.append(f"  [{sev}] duplicate key {d['keys']} at {', '.join(d['locations'])}")

    for g in dup_paper_groups:
        entry_notes.append(f"  [minor] duplicate paper ({g['reason']}): {', '.join(g['keys'])}")

    for e in entries:
        for li in lint_entry(e):
            if li.severity == SEV_CRITICAL:
                crit_count += 1
            elif li.severity == SEV_MAJOR:
                major_count += 1
            if li.severity != "info" or args.verbose:
                entry_notes.append(
                    f"  [{li.severity}] {e.key} ({Path(e.source_file).name}:{e.line_number}): {li.message}"
                )

    print(
        f"[bib-checker lint] {len(entries)} entries | critical={crit_count} major={major_count} "
        f"dup_keys={len(dup_key_issues)} dup_papers={len(dup_paper_groups)}"
    )
    if args.tex:
        print(f"  missing_cite_keys={len(missing_keys)} uncited={len(uncited_keys)}")
        if missing_keys:
            print(f"  missing: {', '.join(missing_keys)}")
        if uncited_keys and args.verbose:
            print(f"  uncited: {', '.join(uncited_keys)}")
    for line in entry_notes:
        print(line)

    if args.fail_on == "critical" and crit_count > 0:
        return 1
    if args.fail_on == "major" and (crit_count > 0 or major_count > 0):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bib-checker",
        description=(
            "Zero-dependency multi-source BibTeX verification, hallucination detection, "
            "retraction audit, and preprint-to-venue upgrade checker."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    lint_cmd = sub.add_parser(
        "lint",
        help="Offline fast lint: syntax, duplicates, missing/uncited cite keys, bad DOIs, acronyms.",
    )
    lint_cmd.add_argument("--bib", nargs="+", required=True, help="One or more .bib files.")
    lint_cmd.add_argument(
        "--tex", default=None, help="Root .tex file or directory to scan recursively."
    )
    lint_cmd.add_argument(
        "--verbose", action="store_true", help="Also show info-level notes and uncited keys."
    )
    lint_cmd.add_argument(
        "--fail-on",
        choices=("none", "critical", "major"),
        default="none",
        help="Return exit code 1 when issues at or above this severity exist.",
    )

    chk = sub.add_parser(
        "check",
        help="Verify one or more .bib files against online academic APIs and optional rebiber DB.",
    )
    chk.add_argument(
        "--name", default=None, help="Report filename prefix (defaults to first .bib stem)."
    )
    chk.add_argument("--bib", nargs="+", required=True, help="One or more .bib files.")
    chk.add_argument(
        "--tex", default=None, help="Root .tex file (or directory) to scan citations recursively."
    )
    chk.add_argument(
        "--paperlinks", default=None, help="Optional paperlinks.tex file to cross-check URLs."
    )
    chk.add_argument(
        "--out-dir", default="bib-checker-reports", help="Output directory for reports."
    )
    chk.add_argument(
        "--cache-dir",
        default=None,
        help="Directory for persistent SQLite HTTP & rebiber index caches (default: ~/.cache/bib-checker).",
    )
    chk.add_argument("--env-file", default=None, help="Optional path to a .env file with API keys.")
    chk.add_argument(
        "--rebiber-data",
        default=None,
        help="Path to rebiber's `rebiber/data` directory (or set REBIBER_DATA_DIR).",
    )
    chk.add_argument(
        "--workers", type=int, default=6, help="Concurrent worker threads (default: 6)."
    )
    chk.add_argument(
        "--email", default=None, help="Optional contact email for Crossref polite pool."
    )
    chk.add_argument(
        "--only-cited", action="store_true", help="Only verify entries actually cited in --tex."
    )
    chk.add_argument(
        "--no-upgrades", action="store_true", help="Skip preprint -> published upgrade discovery."
    )
    chk.add_argument("--no-urls", action="store_true", help="Skip direct HTTP URL verification.")
    chk.add_argument(
        "--no-retractions", action="store_true", help="Skip Crossref Retraction Watch batch check."
    )
    chk.add_argument(
        "--no-recent-acl", action="store_true", help="Skip loading latest ACL Anthology volumes."
    )
    chk.add_argument(
        "--fail-on",
        choices=("none", "critical", "major"),
        default="none",
        help="Return exit code 1 when issues at or above this severity exist.",
    )

    idx_cmd = sub.add_parser(
        "build-rebiber-index",
        help="Build compact SQLite index from rebiber's bundled JSON database.",
    )
    idx_cmd.add_argument(
        "--rebiber-data", required=True, help="Path to rebiber's `rebiber/data` directory."
    )
    idx_cmd.add_argument(
        "--out",
        default=None,
        help="Output SQLite index path (default: <cache-dir>/rebiber_index.sqlite).",
    )
    idx_cmd.add_argument(
        "--rebuild", action="store_true", help="Force rebuild even if cache matches."
    )

    args = parser.parse_args(argv)

    if args.command == "lint":
        return _run_lint(args)

    if args.command == "build-rebiber-index":
        out_path = Path(args.out) if args.out else (_default_cache_dir() / "rebiber_index.sqlite")
        idx = RebiberIndex.build_or_open(args.rebiber_data, out_path, rebuild=args.rebuild)
        print(f"Indexed {idx.count:,} entries into {idx.sqlite_path}")
        idx.close()
        return 0

    if args.command == "check":
        _load_env_files(args.env_file)
        cache_dir = Path(args.cache_dir) if args.cache_dir else _default_cache_dir()
        cache_dir.mkdir(parents=True, exist_ok=True)
        rebiber_data = args.rebiber_data or os.environ.get("REBIBER_DATA_DIR")
        email = args.email or os.environ.get("CROSSREF_EMAIL")
        name = args.name or _derive_name(args.bib)

        rebiber_idx = None
        if rebiber_data:
            rebiber_idx = RebiberIndex.build_or_open(
                rebiber_data, cache_dir / "rebiber_index.sqlite"
            )
            print(
                f"[bib-checker] Loaded rebiber index: {rebiber_idx.count:,} records",
                file=sys.stderr,
            )
        try:
            report = audit_survey(
                target_name=name,
                bib_files=args.bib,
                tex_root=args.tex,
                paperlinks_tex=args.paperlinks,
                rebiber_index=rebiber_idx,
                cache_path=cache_dir / "http_cache.sqlite",
                workers=args.workers,
                check_upgrades=not args.no_upgrades,
                check_urls=not args.no_urls,
                check_retractions=not args.no_retractions,
                use_recent_acl_index=not args.no_recent_acl,
                email=email,
                only_cited=args.only_cited,
            )
        finally:
            if rebiber_idx:
                rebiber_idx.close()

        paths = write_reports(report, args.out_dir)
        s = report.stats
        print(
            f"[bib-checker] Done: {report.target_name} "
            f"({report.total_entries} entries, {report.cited_entries_count} cited)"
        )
        print(
            f"  verified={s.get('verified', 0)}  upgrade={s.get('upgrade_available', 0)}  "
            f"needs_review={s.get('needs_review', 0)}  "
            f"likely_hallucination={s.get('likely_hallucination', 0)}  "
            f"unconfirmed={s.get('unconfirmed', 0)}  uncheckable={s.get('uncheckable', 0)}"
        )
        print(
            f"  missing_cite_keys={len(report.missing_cite_keys)}  uncited={len(report.uncited_keys)}  "
            f"dup_keys={len(report.duplicate_key_issues)}  dup_papers={len(report.duplicate_paper_groups)}"
        )
        print(f"  reports: {paths['markdown']} | {paths['issues_json']} | {paths['csv']}")

        crit = sum(
            1
            for r in report.results
            if r.severity == SEV_CRITICAL or r.status == LIKELY_HALLUCINATION
        )
        maj = sum(1 for r in report.results if r.severity == SEV_MAJOR)
        if args.fail_on == "critical" and crit > 0:
            return 1
        if args.fail_on == "major" and (crit > 0 or maj > 0):
            return 1
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
