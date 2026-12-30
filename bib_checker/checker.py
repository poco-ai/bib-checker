"""Core verification engine orchestrating multi-source checks, upgrades, retractions, and diffs."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .cache import RateLimitedHTTPCache
from .lint import find_duplicates, is_uncheckable, lint_entry
from .matching import (
    compare_authors,
    extract_year,
    is_preprint_candidate,
    is_preprint_venue,
    is_same_paper,
    normalize_text,
    pages_equal,
    title_exact_or_cosmetic,
    title_similarity,
    venues_compatible,
)
from .models import (
    LIKELY_HALLUCINATION,
    NEEDS_REVIEW,
    SEV_CRITICAL,
    SEV_ENRICHMENT,
    SEV_INFO,
    SEV_MAJOR,
    SEV_MINOR,
    SEV_UPGRADE,
    UNCHECKABLE,
    UNCONFIRMED,
    UPGRADE_AVAILABLE,
    VERIFIED,
    AuditReport,
    BibEntry,
    Candidate,
    EntryAuditResult,
    FieldIssue,
    LintIssue,
)
from .parser import find_citation_keys, normalize_doi, parse_bib_files, parse_paperlinks_tex
from .providers import ProviderHub
from .rebiber_format import build_suggested_bibtex
from .rebiber_index import RebiberIndex

_SEV_RANK = {
    "ok": 0,
    SEV_INFO: 1,
    SEV_ENRICHMENT: 2,
    SEV_MINOR: 3,
    SEV_UPGRADE: 4,
    SEV_MAJOR: 5,
    SEV_CRITICAL: 6,
}

_ACCEPTED_COMMENT_RE = re.compile(
    r"\b(?:accepted|to appear|published|appears|appearing|camera[- ]ready|oral|spotlight|poster)\b"
    r".{0,45}\b(?:acl|emnlp|naacl|eacl|aacl|ijcnlp|coling|conll|tacl|findings|"
    r"iclr|icml|neurips|nips|colm|tmlr|jmlr|cvpr|iccv|eccv|wacv|aaai|ijcai|"
    r"kdd|sigir|www|wsdm|cikm|chi|uai|aistats|miccai|nature|lancet|nejm|jama|bmj|science|tpami|ieee|acm)\b",
    re.IGNORECASE,
)


def _max_sev(*sevs: str) -> str:
    return max(sevs, key=lambda s: _SEV_RANK.get(s, 0)) if sevs else "ok"


def _first_author_surname(entry: BibEntry) -> str:
    from .matching import parse_author_identity, split_authors

    auths = split_authors(entry.author_raw)
    if not auths:
        return ""
    return parse_author_identity(auths[0])["last"]


def _entry_is_preprint(entry: BibEntry) -> bool:
    if entry.doi and not entry.acl_id and not is_preprint_venue(entry.venue):
        return False
    if entry.acl_id:
        return False
    if entry.venue and not is_preprint_venue(entry.venue):
        return False
    return bool(
        entry.arxiv_id
        or is_preprint_venue(entry.venue)
        or "preprints.org" in entry.url.lower()
        or "medrxiv.org" in entry.url.lower()
        or "biorxiv.org" in entry.url.lower()
    )


def _is_specific_title(title: str) -> bool:
    toks = normalize_text(title).split()
    if len(toks) < 5:
        return False
    generic = {
        "about",
        "based",
        "from",
        "large",
        "learning",
        "model",
        "models",
        "paper",
        "study",
        "using",
        "with",
        "toward",
        "towards",
        "survey",
    }
    specific = [t for t in toks if len(t) >= 4 and t not in generic]
    return len(set(specific)) >= 2


def audit_survey(
    *,
    target_name: str,
    bib_files: list[str | Path],
    tex_root: str | Path | None = None,
    paperlinks_tex: str | Path | None = None,
    rebiber_index: RebiberIndex | None = None,
    cache_path: str | Path | None = None,
    workers: int = 6,
    check_upgrades: bool = True,
    check_urls: bool = True,
    check_retractions: bool = True,
    use_recent_acl_index: bool = True,
    email: str | None = None,
    only_cited: bool = False,
) -> AuditReport:
    entries, parse_warnings = parse_bib_files(bib_files)

    # Citation tracking from .tex
    cited_keys: set[str] = set()
    missing_cite_keys: list[str] = []
    uncited_keys: list[str] = []
    bib_key_set = {e.key for e in entries if e.key}
    bib_key_lower_map = {e.key.lower(): e.key for e in entries if e.key}
    if tex_root:
        cited_keys, _visited = find_citation_keys(tex_root)
        if "*" in cited_keys:
            for e in entries:
                e.cited = True
        else:
            for e in entries:
                e.cited = e.key in cited_keys or e.key.lower() in {k.lower() for k in cited_keys}
            missing_cite_keys = sorted(
                k
                for k in cited_keys
                if k != "*" and k not in bib_key_set and k.lower() not in bib_key_lower_map
            )
            uncited_keys = sorted(e.key for e in entries if not e.cited and e.key)

    paperlinks: dict[str, str] = parse_paperlinks_tex(paperlinks_tex) if paperlinks_tex else {}
    dup_key_issues, dup_paper_groups = find_duplicates(entries)
    dup_key_map: dict[str, dict[str, Any]] = {d["key_lower"]: d for d in dup_key_issues}
    parse_warn_map: dict[str, list[dict]] = {}
    for w in parse_warnings:
        parse_warn_map.setdefault(w["key"], []).append(w)

    selected_entries = [e for e in entries if e.cited] if (only_cited and tex_root) else entries

    http = RateLimitedHTTPCache(cache_path=cache_path, email=email)
    hub = ProviderHub(http)

    try:
        # 1. Batch-prefetch arXiv metadata (fast + polite!)
        import sys

        arxiv_ids = [e.arxiv_id for e in selected_entries if e.arxiv_id]
        print(
            f"[bib-checker] Prefetching {len(arxiv_ids)} arXiv IDs...", file=sys.stderr, flush=True
        )
        prefetched_arxiv = hub.batch_prefetch_arxiv(arxiv_ids) if arxiv_ids else {}
        print(
            f"[bib-checker] Prefetched {len(prefetched_arxiv)} arXiv records.",
            file=sys.stderr,
            flush=True,
        )

        # 1b. Batch-prefetch Semantic Scholar metadata (if S2_API_KEY configured)
        prefetched_s2: dict[str, list[Candidate]] = {}
        if hub.s2_api_key:
            print(
                f"[bib-checker] Batch-prefetching Semantic Scholar for {len(selected_entries)} entries...",
                file=sys.stderr,
                flush=True,
            )
            prefetched_s2 = hub.batch_prefetch_s2(selected_entries)
            print(
                f"[bib-checker] Prefetched Semantic Scholar hits for {len(prefetched_s2)} entries.",
                file=sys.stderr,
                flush=True,
            )

        # 2. Warm latest ACL Anthology volumes (2026 EMNLP + TACL) once for upgrade & miss verification
        if use_recent_acl_index:
            print(
                "[bib-checker] Loading latest ACL Anthology volumes (EMNLP 2026 / TACL)...",
                file=sys.stderr,
                flush=True,
            )
            hub.search_recent_acl_venues("warmup")
            print("[bib-checker] ACL volumes ready.", file=sys.stderr, flush=True)

        # 3. Parallel per-entry verification
        results: list[EntryAuditResult] = []
        total_sel = len(selected_entries)
        with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
            futs = {
                executor.submit(
                    _check_single_entry,
                    entry,
                    hub=hub,
                    rebiber_index=rebiber_index,
                    prefetched_arxiv=prefetched_arxiv,
                    prefetched_s2=prefetched_s2,
                    dup_key_info=dup_key_map.get(entry.key.lower()),
                    parse_warnings=parse_warn_map.get(entry.key, []),
                    paperlink_url=paperlinks.get(entry.key, ""),
                    check_upgrades=check_upgrades,
                    check_urls=check_urls,
                    use_recent_acl_index=use_recent_acl_index,
                ): idx
                for idx, entry in enumerate(selected_entries)
            }
            indexed_results: dict[int, EntryAuditResult] = {}
            for done_cnt, fut in enumerate(as_completed(futs), start=1):
                idx = futs[fut]
                indexed_results[idx] = fut.result()
                if done_cnt % 25 == 0 or done_cnt == total_sel:
                    print(
                        f"[bib-checker] Progress: {done_cnt}/{total_sel}",
                        file=sys.stderr,
                        flush=True,
                    )
            results = [indexed_results[i] for i in range(total_sel)]

        # 4. Batch Retraction Watch check across ALL resolved DOIs
        if check_retractions:
            doi_pool: set[str] = set()
            for e, r in zip(selected_entries, results, strict=True):
                if e.doi:
                    doi_pool.add(e.doi)
                if r.best_match and r.best_match.doi:
                    doi_pool.add(r.best_match.doi)
                if r.upgrade_candidate and r.upgrade_candidate.doi:
                    doi_pool.add(r.upgrade_candidate.doi)
            notices = hub.fetch_editorial_notices_batch(sorted(doi_pool))
            if notices:
                for e, r in zip(selected_entries, results, strict=True):
                    matched_notice = None
                    for cand_doi in (
                        e.doi,
                        r.best_match.doi if r.best_match else "",
                        r.upgrade_candidate.doi if r.upgrade_candidate else "",
                    ):
                        nd = normalize_doi(cand_doi) if cand_doi else ""
                        if nd and nd in notices:
                            matched_notice = {**notices[nd], "doi_checked": nd}
                            break
                    if matched_notice:
                        r.editorial_notice = matched_notice
                        sev = SEV_CRITICAL if matched_notice["kind"] == "retracted" else SEV_MAJOR
                        msg = (
                            f"Paper is marked as RETRACTED/WITHDRAWN (notice DOI: {matched_notice.get('doi', '')})"
                            if matched_notice["kind"] == "retracted"
                            else f"Paper has an EXPRESSION OF CONCERN (notice DOI: {matched_notice.get('doi', '')})"
                        )
                        r.field_issues.insert(
                            0,
                            FieldIssue(
                                "editorial_status",
                                sev,
                                matched_notice["kind"],
                                "active",
                                matched_notice["kind"],
                                "crossref_retraction_watch",
                                msg,
                            ),
                        )
                        r.status = NEEDS_REVIEW
                        r.severity = _max_sev(r.severity, sev)
                        r.reasons.insert(0, msg)
                        r.summary = msg

    finally:
        http.close()

    stats: dict[str, int] = {
        VERIFIED: 0,
        UPGRADE_AVAILABLE: 0,
        NEEDS_REVIEW: 0,
        LIKELY_HALLUCINATION: 0,
        UNCONFIRMED: 0,
        UNCHECKABLE: 0,
        "severity_critical": 0,
        "severity_major": 0,
        "severity_upgrade": 0,
        "severity_minor": 0,
        "severity_enrichment": 0,
        "severity_ok": 0,
    }
    for r in results:
        stats[r.status] = stats.get(r.status, 0) + 1
        sk = f"severity_{r.severity}"
        stats[sk] = stats.get(sk, 0) + 1

    return AuditReport(
        target_name=target_name,
        bib_files=[str(p) for p in bib_files],
        tex_root=str(tex_root) if tex_root else "",
        total_entries=len(entries),
        cited_entries_count=sum(1 for e in entries if e.cited),
        missing_cite_keys=missing_cite_keys,
        uncited_keys=uncited_keys,
        duplicate_key_issues=dup_key_issues,
        duplicate_paper_groups=dup_paper_groups,
        results=results,
        generated_at=datetime.now(timezone.utc).isoformat(),
        rebiber_db_loaded=rebiber_index.count if rebiber_index else 0,
        stats=stats,
    )


def _check_single_entry(
    entry: BibEntry,
    *,
    hub: ProviderHub,
    rebiber_index: RebiberIndex | None,
    prefetched_arxiv: dict[str, list[Candidate]],
    prefetched_s2: dict[str, list[Candidate]],
    dup_key_info: dict[str, Any] | None,
    parse_warnings: list[dict],
    paperlink_url: str,
    check_upgrades: bool,
    check_urls: bool,
    use_recent_acl_index: bool,
) -> EntryAuditResult:
    lint_issues = lint_entry(entry)
    for w in parse_warnings:
        lint_issues.append(LintIssue(w["code"], SEV_MAJOR, w["message"]))
    if dup_key_info:
        if dup_key_info["same_paper"]:
            lint_issues.append(
                LintIssue(
                    "duplicate_key_same_paper",
                    SEV_MAJOR,
                    f"Duplicate citation key '{entry.key}' appears multiple times ({', '.join(dup_key_info['locations'])}).",
                )
            )
        else:
            lint_issues.append(
                LintIssue(
                    "duplicate_key_collision",
                    SEV_CRITICAL,
                    f"Citation key '{entry.key}' is reused for DIFFERENT papers ({', '.join(dup_key_info['locations'])}).",
                )
            )

    if (
        paperlink_url
        and entry.url
        and paperlink_url.rstrip("/").lower() != entry.url.rstrip("/").lower()
    ):
        lint_issues.append(
            LintIssue(
                "paperlink_url_mismatch",
                SEV_MINOR,
                f"paperlinks.tex URL differs from bib URL: paperlinks={paperlink_url!r} vs bib={entry.url!r}",
                "url",
            )
        )

    sources_checked: list[str] = []
    source_errors: dict[str, str] = {}
    id_candidates: list[Candidate] = []
    search_candidates: list[Candidate] = []
    field_issues: list[FieldIssue] = []
    reasons: list[str] = []
    url_http_status: int | None = None

    def safe_call(src_label: str, fn):
        sources_checked.append(src_label)
        try:
            return fn()
        except Exception as exc:
            source_errors[src_label] = str(exc)
            return None

    # --- Stage 1: Explicit identifiers ---
    if entry.acl_id:
        c = safe_call("acl_anthology", lambda: hub.fetch_acl_anthology_by_id(entry.acl_id))
        if c:
            id_candidates.append(c)
        elif "acl_anthology" not in source_errors:
            field_issues.append(
                FieldIssue(
                    "acl_id",
                    SEV_CRITICAL,
                    "acl_id_not_found",
                    entry.acl_id,
                    "",
                    "acl_anthology",
                    f"ACL Anthology ID '{entry.acl_id}' returned 404 (not found)!",
                )
            )

    if entry.openreview_id:
        c = safe_call("openreview_id", lambda: hub.fetch_openreview_by_id(entry.openreview_id))
        if c:
            id_candidates.append(c)
        elif "openreview_id" not in source_errors:
            field_issues.append(
                FieldIssue(
                    "openreview_id",
                    SEV_MAJOR,
                    "openreview_not_found",
                    entry.openreview_id,
                    "",
                    "openreview",
                    f"OpenReview forum ID '{entry.openreview_id}' not found.",
                )
            )

    if entry.doi:
        c = safe_call("crossref_doi", lambda: hub.fetch_crossref_by_doi(entry.doi))
        if c:
            id_candidates.append(c)
        else:
            # Try OpenAlex DOI lookup & EuropePMC DOI lookup as secondary checks before declaring DOI invalid!
            c_oa = safe_call("openalex_doi", lambda: hub.fetch_openalex_by_doi(entry.doi))
            if c_oa:
                id_candidates.append(c_oa)
            c_epmc = safe_call(
                "europepmc_doi", lambda: (hub.search_europepmc("", doi=entry.doi) or [None])[0]
            )
            if c_epmc:
                id_candidates.append(c_epmc)
            if not c_oa and not c_epmc and "crossref_doi" not in source_errors:
                # Could be malformed ACL DOI (like missing /v1/) already resolved by ACL Anthology above!
                acl_match = next((x for x in id_candidates if x.source == "acl_anthology"), None)
                if not acl_match:
                    field_issues.append(
                        FieldIssue(
                            "doi",
                            SEV_MAJOR,
                            "doi_not_found",
                            entry.doi,
                            "",
                            "crossref",
                            f"DOI '{entry.doi}' was not found in Crossref, OpenAlex, or Europe PMC.",
                        )
                    )

    if entry.pmid:
        c = safe_call("pubmed", lambda: hub.fetch_pubmed_by_pmid(entry.pmid))
        if c:
            id_candidates.append(c)

    if entry.arxiv_id:
        sources_checked.append("arxiv")
        acands = list(prefetched_arxiv.get(entry.arxiv_id.lower(), []))
        if not acands:
            fetched = safe_call("arxiv_single", lambda: hub.fetch_arxiv_by_id(entry.arxiv_id))
            if fetched:
                acands.extend(fetched)
        if not acands:
            dc = safe_call("datacite", lambda: hub.fetch_datacite_arxiv(entry.arxiv_id))
            if dc:
                acands.append(dc)
        if acands:
            id_candidates.extend(acands)
        elif "arxiv_single" not in source_errors and "datacite" not in source_errors:
            field_issues.append(
                FieldIssue(
                    "arxiv_id",
                    SEV_CRITICAL,
                    "arxiv_not_found",
                    entry.arxiv_id,
                    "",
                    "arxiv",
                    f"arXiv ID '{entry.arxiv_id}' could not be found on arXiv or DataCite!",
                )
            )
        # Query OpenAlex by arXiv DataCite DOI (catches published venue upgrades even when the title changed AND checks is_retracted!)
        if check_upgrades or not acands:
            oa_ax = safe_call("openalex_arxiv", lambda: hub.fetch_openalex_by_arxiv(entry.arxiv_id))
            if oa_ax:
                if oa_ax.raw.get("is_retracted"):
                    field_issues.append(
                        FieldIssue(
                            "editorial_status",
                            SEV_CRITICAL,
                            "retracted",
                            "active",
                            "retracted",
                            "openalex",
                            "OpenAlex marks this paper as RETRACTED!",
                        )
                    )
                if not is_preprint_candidate(oa_ax):
                    search_candidates.append(oa_ax)
                else:
                    id_candidates.append(oa_ax)

    # Direct URL check for non-arXiv/non-ACL/non-OpenReview/non-DOI URLs (NeurIPS, PMLR, CVF, ICLR, Preprints, GitHub, Web)
    if check_urls and entry.url:
        low_url = entry.url.lower()
        already_verified_host = (
            (
                entry.acl_id
                and "aclanthology.org" in low_url
                and any(c.source == "acl_anthology" for c in id_candidates)
            )
            or (
                entry.arxiv_id
                and "arxiv.org" in low_url
                and any(c.source in {"arxiv", "datacite"} for c in id_candidates)
            )
            or (
                entry.openreview_id
                and "openreview.net" in low_url
                and any(c.source == "openreview" for c in id_candidates)
            )
            or (
                "doi.org/" in low_url
                and entry.doi
                and any(c.source in {"crossref", "openalex", "europepmc"} for c in id_candidates)
            )
        )
        if not already_verified_host:
            res = safe_call("url_check", lambda: hub.fetch_direct_url_candidate(entry.url))
            if isinstance(res, tuple):
                url_http_status, url_cand = res
                if url_http_status in (404, 410):
                    field_issues.append(
                        FieldIssue(
                            "url",
                            SEV_MAJOR,
                            "broken_url",
                            entry.url,
                            f"HTTP {url_http_status}",
                            "url_check",
                            f"URL returned HTTP {url_http_status} (broken link): {entry.url}",
                        )
                    )
                if url_cand:
                    id_candidates.append(url_cand)

    # Incorporate Semantic Scholar batch hits (if available)
    s2_hits = list(prefetched_s2.get(entry.key, []))
    if s2_hits:
        sources_checked.append("semanticscholar_batch")
        for sc in s2_hits:
            if not is_preprint_candidate(sc):
                search_candidates.append(sc)
                id_candidates.append(sc)
            else:
                id_candidates.append(sc)

    # Check if we already have a strong non-preprint ID match
    def _strong_id_match(c: Candidate) -> bool:
        ts = title_similarity(entry.title, c.title)
        return ts >= 0.85

    has_strong_id_auth = any(
        not is_preprint_candidate(c) and _strong_id_match(c) for c in id_candidates
    )
    has_strong_id_any = any(_strong_id_match(c) for c in id_candidates)
    is_preprint_entry = _entry_is_preprint(entry)

    # --- Stage 2: Local rebiber & recent ACL Anthology volume index ---
    if entry.title and rebiber_index and (not has_strong_id_auth or check_upgrades):
        sources_checked.append("rebiber")
        rcands = rebiber_index.lookup_title(entry.title, include_preprints=False)
        search_candidates.extend(rcands)

    if (
        entry.title
        and use_recent_acl_index
        and (not has_strong_id_auth or (check_upgrades and is_preprint_entry))
    ):
        sources_checked.append("acl_volumes_2024_2026")
        acls = hub.search_recent_acl_venues(entry.title, min_year=2020)
        search_candidates.extend(acls)

    # --- Stage 3: Live discovery for unverified entries OR preprint->published upgrade check! ---
    need_discovery = not has_strong_id_any
    need_upgrade_search = check_upgrades and is_preprint_entry
    # Also check OpenReview for ICLR/NeurIPS/COLM/TMLR entries without authoritative ID verification
    venue_low = entry.venue.lower()
    want_openreview = (
        need_discovery
        or need_upgrade_search
        or any(
            m in venue_low
            for m in (
                "iclr",
                "learning representations",
                "neurips",
                "nips",
                "neural information processing",
                "colm",
                "language modeling",
                "tmlr",
                "machine learning research",
            )
        )
    )

    if entry.title and (need_discovery or need_upgrade_search):
        fa = _first_author_surname(entry)
        cr_cands = safe_call(
            "crossref_search", lambda: hub.search_crossref(entry.title, first_author=fa)
        )
        if cr_cands:
            search_candidates.extend(cr_cands)
        if hub.openalex_api_key:
            oa_cands = safe_call("openalex_search", lambda: hub.search_openalex(entry.title))
            if oa_cands:
                search_candidates.extend(oa_cands)
        if hub.s2_api_key and (need_discovery or not s2_hits):
            s2_cands = safe_call("semanticscholar_search", lambda: hub.search_s2(entry.title))
            if s2_cands:
                search_candidates.extend(s2_cands)

    if entry.title and want_openreview and not has_strong_id_auth:
        or_cands = safe_call(
            "openreview_search", lambda: hub.search_openreview(entry.title, include_v1_dblp=True)
        )
        if or_cands:
            search_candidates.extend(or_cands)

    # EuropePMC for medical papers or unresolved entries
    if entry.title and (
        need_discovery
        or (need_upgrade_search and ("medrxiv" in venue_low or "biorxiv" in venue_low))
    ):
        ep_cands = safe_call("europepmc_search", lambda: hub.search_europepmc(entry.title))
        if ep_cands:
            search_candidates.extend(ep_cands)

    # Check non-paper entries (software/webpages/reports)
    all_cands = id_candidates + search_candidates
    if is_uncheckable(entry) and not any(_strong_id_match(c) for c in all_cands):
        # Still report broken URL or lint issues if any!
        top_sev = _max_sev(
            *(li.severity for li in lint_issues), *(fi.severity for fi in field_issues)
        )
        if top_sev in (SEV_CRITICAL, SEV_MAJOR):
            return EntryAuditResult(
                key=entry.key,
                entry_type=entry.entry_type,
                source_file=entry.source_file,
                line_number=entry.line_number,
                cited=entry.cited,
                status=NEEDS_REVIEW,
                severity=top_sev,
                confidence=0.5,
                summary=field_issues[0].message if field_issues else lint_issues[0].message,
                reasons=[x.message for x in field_issues + lint_issues],
                lint_issues=lint_issues,
                field_issues=field_issues,
                sources_checked=sorted(set(sources_checked)),
                source_errors=source_errors,
                original_fields=dict(entry.fields),
                ids=_entry_ids(entry),
            )
        return EntryAuditResult(
            key=entry.key,
            entry_type=entry.entry_type,
            source_file=entry.source_file,
            line_number=entry.line_number,
            cited=entry.cited,
            status=UNCHECKABLE,
            severity=top_sev,
            confidence=0.0,
            summary="Non-paper resource (web/software/report/thesis); verified URL status only."
            if url_http_status == 200
            else "Non-paper resource (web/software/report/thesis); manual check recommended.",
            reasons=[f"URL HTTP status: {url_http_status}"]
            if url_http_status
            else ["No academic identifier or venue."],
            lint_issues=lint_issues,
            field_issues=field_issues,
            sources_checked=sorted(set(sources_checked)),
            source_errors=source_errors,
            original_fields=dict(entry.fields),
            ids=_entry_ids(entry),
        )

    # --- Stage 4: Select best_match (exact identity) AND upgrade_candidate (published peer-reviewed) ---
    bib_year = extract_year(entry.year)

    def _id_matches_entry(c: Candidate) -> bool:
        if entry.acl_id and c.acl_id and entry.acl_id.lower() == c.acl_id.lower():
            return True
        if entry.doi and c.doi and normalize_doi(entry.doi) == normalize_doi(c.doi):
            return True
        if entry.arxiv_id and c.arxiv_id and entry.arxiv_id.lower() == c.arxiv_id.lower():
            return True
        if entry.openreview_id and c.openreview_id and entry.openreview_id == c.openreview_id:
            return True
        if entry.pmid and c.identifier == entry.pmid and c.source in {"pubmed", "europepmc"}:
            return True
        return bool(
            c.source in {"url_meta", "github"}
            and entry.url
            and c.url.rstrip("/").lower() == entry.url.rstrip("/").lower()
        )

    def _score_best(c: Candidate) -> tuple:
        ts = title_similarity(entry.title, c.title)
        ac = compare_authors(entry.author_raw, c.authors)
        ascore = ac["score"] if ac["score"] is not None else 0.0
        id_m = _id_matches_entry(c)
        # Prefer matching authoritative non-preprint over preprint unless entry itself is a preprint!
        prefer_non_pre = (not is_preprint_entry and not is_preprint_candidate(c)) or (
            is_preprint_entry and is_preprint_candidate(c) and id_m
        )
        src_prio = {
            "acl_anthology": 7,
            "pubmed": 6,
            "url_meta": 5,
            "openreview": 5,
            "crossref": 5,
            "rebiber": 5,
            "openreview_dblp": 4,
            "europepmc": 3,
            "openalex": 4,
            "semanticscholar": 4,
            "arxiv": 4 if is_preprint_entry else 2,
            "datacite": 1,
            "github": 2,
        }.get(c.source, 1)
        year_ok = bib_year is None or c.year is None or abs(bib_year - c.year) <= 1
        same_ok = ts >= 0.85 and (ac["status"] != "major_mismatch" or ascore >= 0.5)
        return (
            1 if (id_m and same_ok) else 0,
            1 if (same_ok and prefer_non_pre) else 0,
            1 if same_ok else 0,
            1 if c.is_authoritative else 0,
            1 if year_ok else 0,
            round(ts, 2),
            round(ascore, 2),
            src_prio,
        )

    ranked_all = sorted(all_cands, key=_score_best, reverse=True)

    # Check if an explicit ID points to a COMPLETELY DIFFERENT paper (classic hallucinated ID!)
    id_mismatch_cand: Candidate | None = None
    for c in id_candidates:
        if _id_matches_entry(c) and c.source in {
            "acl_anthology",
            "crossref",
            "arxiv",
            "openreview",
            "pubmed",
            "url_meta",
        }:
            ts = title_similarity(entry.title, c.title)
            ac = compare_authors(entry.author_raw, c.authors)
            if ts < 0.65 and (ac["score"] is None or ac["score"] < 0.35):
                id_mismatch_cand = c
                break

    best_match: Candidate | None = None
    if ranked_all:
        top = ranked_all[0]
        ts = title_similarity(entry.title, top.title)
        ac = compare_authors(entry.author_raw, top.authors)
        if _id_matches_entry(top) and ts >= 0.72:
            best_match = top
        elif _id_matches_entry(top) and ac["first_match"] and (ac["score"] or 0.0) >= 0.50:
            # Same ID + same first author & >=50% authors -> renamed paper version!
            best_match = top
        elif ts >= 0.88 and (
            ac["status"] == "not_available" or ac["first_match"] or (ac["score"] or 0.0) >= 0.50
        ):
            best_match = top

    # Also check arXiv v1 when arXiv latest exists and entry mismatches latest (title/authors revised!)
    arxiv_v1_note = ""
    if (
        best_match
        and best_match.source == "arxiv"
        and len(prefetched_arxiv.get(entry.arxiv_id.lower(), [])) == 0
    ):
        pass
    if entry.arxiv_id and best_match and best_match.source == "arxiv":
        ac_bm = compare_authors(entry.author_raw, best_match.authors)
        if not title_exact_or_cosmetic(entry.title, best_match.title) or ac_bm["status"] not in (
            "match",
            "truncated_match",
            "not_available",
        ):
            # Try fetching v1 specifically to see if bib matches v1!
            v1_cands = safe_call("arxiv_v1", lambda: hub.fetch_arxiv_by_id(entry.arxiv_id)) or []
            for vc in v1_cands:
                if vc.arxiv_version == "v1":
                    if title_exact_or_cosmetic(entry.title, vc.title) and compare_authors(
                        entry.author_raw, vc.authors
                    )["status"] in ("match", "truncated_match"):
                        arxiv_v1_note = f"Bib matches arXiv v1, but paper was updated in {best_match.arxiv_version or 'later version'} (title/authors revised)."
                    break

    # Check if bib has a non-preprint venue while best_match is only a preprint (e.g., rejected or venue unconfirmed!)
    # First: if bib claims a conference/journal, check whether ANY candidate matches THAT venue!
    best_venue_match: Candidate | None = None
    if not is_preprint_entry and entry.venue:
        for c in ranked_all:
            if is_preprint_candidate(c):
                continue
            if not is_same_paper(
                entry.title,
                entry.author_raw,
                bib_year,
                c.title,
                c.authors,
                c.year,
                year_tolerance=2,
                min_title_sim=0.86,
            ):
                continue
            v_ok, _ = venues_compatible(entry.venue, c.venue or c.booktitle or c.journal)
            if v_ok:
                best_venue_match = c
                break
        if best_venue_match and best_match and is_preprint_candidate(best_match):
            best_match = best_venue_match

    # Detect preprint -> peer-reviewed published upgrade!
    upgrade_candidate: Candidate | None = None
    arxiv_accepted_comment = ""
    if check_upgrades and is_preprint_entry:
        # Check arXiv journal_ref / doi / comment signals first!
        arxiv_rec = next((c for c in id_candidates if c.source == "arxiv"), None)
        if arxiv_rec:
            if arxiv_rec.raw.get("arxiv_journal_ref"):
                jref = str(arxiv_rec.raw["arxiv_journal_ref"])
                if not is_preprint_venue(jref):
                    arxiv_accepted_comment = f"arXiv lists journal_ref: {jref!r}"
            if arxiv_rec.doi and not arxiv_rec.doi.startswith("10.48550/"):
                # Resolve the published DOI directly!
                pub_c = safe_call(
                    "crossref_arxiv_doi", lambda: hub.fetch_crossref_by_doi(arxiv_rec.doi)
                )
                if pub_c and not is_preprint_candidate(pub_c):
                    search_candidates.append(pub_c)
                    all_cands.append(pub_c)
            comm = str(arxiv_rec.raw.get("arxiv_comment") or "")
            if (
                comm
                and _ACCEPTED_COMMENT_RE.search(comm)
                and not re.search(r"\b(?:not accepted|rejected|withdrawn)\b", comm, re.I)
            ):
                arxiv_accepted_comment = (
                    arxiv_accepted_comment + "; " if arxiv_accepted_comment else ""
                ) + f"arXiv comment: {comm[:140]!r}"

        # Rank all non-preprint, same-paper candidates as upgrade candidates!
        # Also accept OpenAlex records resolved directly by the EXACT same arXiv ID
        # (even if the published title was renamed, as long as authors overlap!).
        upg_pool: list[Candidate] = []
        for c in all_cands:
            if is_preprint_candidate(c):
                continue
            if c.editorial_status in {"rejected", "withdrawn", "desk_rejected", "submitted"}:
                continue
            if not (c.venue or c.booktitle or c.journal):
                continue
            if c.source in {"github", "arxiv", "datacite"}:
                continue
            if c.source == "url_meta" and (
                "arxiv.org" in c.url.lower() or "preprints.org" in c.url.lower()
            ):
                continue
            same_by_arxiv_link = False
            if (
                entry.arxiv_id
                and c.source == "openalex"
                and c.arxiv_id
                and c.arxiv_id.lower() == entry.arxiv_id.lower()
            ):
                ac_oa = compare_authors(entry.author_raw, c.authors)
                if (
                    ac_oa["status"] != "not_available"
                    and (ac_oa["score"] or 0.0) >= 0.45
                    and ac_oa["first_match"]
                ):
                    same_by_arxiv_link = True
            if not same_by_arxiv_link and not is_same_paper(
                entry.title,
                entry.author_raw,
                bib_year,
                c.title,
                c.authors,
                c.year,
                year_tolerance=3,
                min_title_sim=0.88,
            ):
                continue
            # Ensure year is >= bib_year - 1 (published version shouldn't be 3 years older than preprint unless weird)
            if bib_year is not None and c.year is not None and c.year < bib_year - 1:
                continue
            upg_pool.append(c)
        if upg_pool:
            upg_pool.sort(
                key=lambda c: (
                    {
                        "acl_anthology": 7,
                        "rebiber": 6,
                        "openreview": 5,
                        "crossref": 5,
                        "openreview_dblp": 4,
                        "openalex": 4,
                        "semanticscholar": 4,
                        "europepmc": 3,
                    }.get(c.source, 1),
                    1 if c.acl_id else 0,
                    1 if c.doi else 0,
                    1 if c.pages else 0,
                    c.year or 0,
                ),
                reverse=True,
            )
            upgrade_candidate = upg_pool[0]
            # If we found an ACL ID via rebiber/recent_acl/openalex/S2 without full ACL .bib, fetch exact official ACL .bib!
            if upgrade_candidate.acl_id and upgrade_candidate.source != "acl_anthology":
                exact_acl = safe_call(
                    "acl_upgrade", lambda: hub.fetch_acl_anthology_by_id(upgrade_candidate.acl_id)
                )
                if exact_acl:
                    upgrade_candidate = exact_acl
            elif (
                upgrade_candidate.source in {"openalex", "semanticscholar"}
                and upgrade_candidate.doi
                and not upgrade_candidate.pages
            ):
                cr_upg = safe_call(
                    "crossref_upgrade", lambda: hub.fetch_crossref_by_doi(upgrade_candidate.doi)
                )
                if cr_upg and not is_preprint_candidate(cr_upg):
                    upgrade_candidate = cr_upg

    # Also check if entry claimed a venue, yet OpenReview says it was rejected/withdrawn/desk_rejected!
    if not is_preprint_entry and entry.venue:
        for c in all_cands:
            if (
                c.source == "openreview"
                and c.editorial_status in {"rejected", "withdrawn", "desk_rejected"}
                and is_same_paper(
                    entry.title,
                    entry.author_raw,
                    bib_year,
                    c.title,
                    c.authors,
                    c.year,
                    year_tolerance=2,
                    min_title_sim=0.90,
                )
                and not best_venue_match
            ):
                field_issues.append(
                    FieldIssue(
                        "venue",
                        SEV_CRITICAL,
                        f"openreview_{c.editorial_status}",
                        entry.venue,
                        f"{c.venue} ({c.editorial_status})",
                        "openreview",
                        f"OpenReview marks this paper as '{c.editorial_status}' ({c.venue}), NOT accepted at '{entry.venue}'!",
                    )
                )
                break

    # --- Stage 5: Field-by-field comparison against best_match ---
    if id_mismatch_cand and not (best_match and _id_matches_entry(best_match)):
        field_issues.append(
            FieldIssue(
                "identifier",
                SEV_CRITICAL,
                "id_points_to_different_paper",
                f"doi={entry.doi} arxiv={entry.arxiv_id} acl={entry.acl_id} url={entry.url}",
                f"{id_mismatch_cand.source}: {id_mismatch_cand.title!r} ({id_mismatch_cand.year})",
                id_mismatch_cand.source,
                f"Identifier resolves to a DIFFERENT paper: {id_mismatch_cand.title!r}!",
            )
        )

    if best_match:
        _compare_entry_with_candidate(
            entry,
            best_match,
            field_issues,
            arxiv_v1_note=arxiv_v1_note,
            is_preprint_entry=is_preprint_entry,
        )

        # Cross-check secondary authoritative record (e.g. if best_match is url_meta or rebiber, double-check DOI/pages/authors against crossref/acl)
        if best_match.source != "acl_anthology" and best_match.acl_id:
            acl_c = safe_call(
                "acl_cross_check", lambda: hub.fetch_acl_anthology_by_id(best_match.acl_id)
            )
            if acl_c:
                # Re-run on ACL Anthology if stronger!
                best_match = acl_c
                field_issues = [
                    fi
                    for fi in field_issues
                    if fi.code
                    in {
                        "acl_id_not_found",
                        "broken_url",
                        "doi_not_found",
                        "arxiv_not_found",
                        "id_points_to_different_paper",
                    }
                ]
                _compare_entry_with_candidate(
                    entry,
                    best_match,
                    field_issues,
                    arxiv_v1_note=arxiv_v1_note,
                    is_preprint_entry=is_preprint_entry,
                )

    # --- Stage 6: Determine final status, severity, confidence, and suggested BibTeX ---
    suggested_bib = ""
    if upgrade_candidate:
        suggested_bib = build_suggested_bibtex(entry, upgrade_candidate)
    elif best_match and any(
        fi.severity in (SEV_CRITICAL, SEV_MAJOR, SEV_ENRICHMENT) for fi in field_issues
    ):
        suggested_bib = build_suggested_bibtex(entry, best_match)

    # Determine status
    has_crit_field = any(fi.severity == SEV_CRITICAL for fi in field_issues)
    has_major_field = any(fi.severity == SEV_MAJOR for fi in field_issues)
    has_crit_lint = any(li.severity == SEV_CRITICAL for li in lint_issues)
    has_major_lint = any(li.severity == SEV_MAJOR for li in lint_issues)

    # Filter duplicate-key / missing-v1 lint warnings so they don't hide behind VERIFIED
    if id_mismatch_cand and not best_match:
        status = LIKELY_HALLUCINATION
        confidence = 0.05
        summary = f"Identifier points to a different paper: {id_mismatch_cand.title!r}"
        reasons.append(summary)
    elif best_match:
        ts = title_similarity(entry.title, best_match.title)
        ac = compare_authors(entry.author_raw, best_match.authors)
        confidence = round(
            min(1.0, 0.55 * ts + 0.35 * (ac["score"] if ac["score"] is not None else 0.7) + 0.10), 3
        )
        if has_crit_field or has_major_field or has_crit_lint or has_major_lint:
            status = NEEDS_REVIEW
            top_msgs = [
                fi.message for fi in field_issues if fi.severity in (SEV_CRITICAL, SEV_MAJOR)
            ]
            top_msgs += [
                li.message for li in lint_issues if li.severity in (SEV_CRITICAL, SEV_MAJOR)
            ]
            summary = top_msgs[0]
            reasons.extend(top_msgs)
            if upgrade_candidate or arxiv_accepted_comment:
                upg_msg = (
                    f"Peer-reviewed version found ({upgrade_candidate.source}): {upgrade_candidate.venue or upgrade_candidate.booktitle or upgrade_candidate.journal} ({upgrade_candidate.year})"
                    if upgrade_candidate
                    else f"Possible publication update: {arxiv_accepted_comment}"
                )
                reasons.append(upg_msg)
        elif upgrade_candidate or arxiv_accepted_comment:
            status = UPGRADE_AVAILABLE
            if upgrade_candidate:
                summary = f"Preprint verified, AND published version found: {upgrade_candidate.venue or upgrade_candidate.booktitle or upgrade_candidate.journal} ({upgrade_candidate.year}) [{upgrade_candidate.source}]"
                field_issues.append(
                    FieldIssue(
                        "venue",
                        SEV_UPGRADE,
                        "published_version_available",
                        entry.venue or "arXiv",
                        f"{upgrade_candidate.venue or upgrade_candidate.booktitle or upgrade_candidate.journal} ({upgrade_candidate.year}) {upgrade_candidate.doi or upgrade_candidate.url}",
                        upgrade_candidate.source,
                        summary,
                    )
                )
            else:
                summary = f"Preprint verified; {arxiv_accepted_comment}"
                field_issues.append(
                    FieldIssue(
                        "venue",
                        SEV_UPGRADE,
                        "arxiv_acceptance_comment",
                        entry.venue or "arXiv",
                        arxiv_accepted_comment,
                        "arxiv",
                        summary,
                    )
                )
            reasons.append(summary)
        else:
            status = VERIFIED
            summary = f"Verified against {best_match.source}" + (
                f" ({best_match.venue}, {best_match.year})"
                if best_match.venue
                else f" ({best_match.year})"
            )
            reasons.append(summary)
    else:
        # No reliable match found across sources!
        searched_academic = sum(
            1
            for s in (
                "crossref_search",
                "openalex_search",
                "semanticscholar_search",
                "openreview_search",
                "europepmc_search",
            )
            if s in sources_checked and s not in source_errors
        )
        if (
            not field_issues
            and searched_academic >= 2
            and _is_specific_title(entry.title)
            and not source_errors
        ):
            status = LIKELY_HALLUCINATION
            confidence = 0.0
            summary = f"No matching paper found across {searched_academic} independent databases (+ local rebiber/ACL indices)."
            reasons.append(summary)
        else:
            status = UNCONFIRMED
            confidence = 0.0
            if field_issues:
                summary = field_issues[0].message
                reasons.extend(fi.message for fi in field_issues)
            else:
                summary = (
                    "Could not confirm match automatically (needs manual/browser verification)."
                )
                reasons.append(summary)
            if source_errors:
                reasons.append(f"Source errors: {source_errors}")

    # Add minor/enrichment/info notes to reasons if status isn't VERIFIED, keep top severity accurate
    extra_sevs = [li.severity for li in lint_issues] + [fi.severity for fi in field_issues]
    if status == LIKELY_HALLUCINATION:
        top_sev = SEV_CRITICAL
    elif status == UNCONFIRMED:
        top_sev = _max_sev(SEV_MAJOR if field_issues else SEV_MINOR, *extra_sevs)
    else:
        top_sev = _max_sev(*extra_sevs) if extra_sevs else "ok"

    if arxiv_v1_note:
        reasons.append(arxiv_v1_note)

    return EntryAuditResult(
        key=entry.key,
        entry_type=entry.entry_type,
        source_file=entry.source_file,
        line_number=entry.line_number,
        cited=entry.cited,
        status=status,
        severity=top_sev,
        confidence=confidence,
        summary=summary,
        reasons=reasons,
        lint_issues=lint_issues,
        field_issues=field_issues,
        upgrade_candidate=upgrade_candidate,
        best_match=best_match,
        candidates=ranked_all[:5],
        sources_checked=sorted(set(sources_checked)),
        source_errors=source_errors,
        suggested_bibtex=suggested_bib,
        original_fields=dict(entry.fields),
        ids=_entry_ids(entry),
    )


def _compare_entry_with_candidate(
    entry: BibEntry,
    cand: Candidate,
    field_issues: list[FieldIssue],
    *,
    arxiv_v1_note: str = "",
    is_preprint_entry: bool = False,
) -> None:
    # 1. Title
    if entry.title and cand.title and not title_exact_or_cosmetic(entry.title, cand.title):
        ts = title_similarity(entry.title, cand.title)
        sev = SEV_MAJOR if ts < 0.96 else SEV_MINOR
        msg = f"Title differs from {cand.source} (sim={ts:.3f})"
        if arxiv_v1_note:
            msg += f" — {arxiv_v1_note}"
        field_issues.append(
            FieldIssue(
                "title",
                sev,
                "title_mismatch" if sev == SEV_MAJOR else "title_minor_diff",
                entry.title,
                cand.title,
                cand.source,
                msg,
            )
        )

    # 2. Authors (strict, checks every author!)
    if entry.author_raw and cand.authors:
        ac = compare_authors(entry.author_raw, cand.authors)
        st = ac["status"]
        if st == "major_mismatch":
            details = []
            if ac["extra_in_bib"]:
                details.append(f"extra/wrong in Bib: {', '.join(ac['extra_in_bib'][:6])}")
            if ac["missing_in_bib"]:
                details.append(f"missing in Bib: {', '.join(ac['missing_in_bib'][:6])}")
            if ac["first_match"] is False:
                details.append("different first author")
            msg = (
                f"Author mismatch vs {cand.source} ({ac['bib_count']} in Bib vs {ac['retrieved_count']} official): "
                + "; ".join(details)
            )
            sev = SEV_CRITICAL if (ac["score"] or 0.0) < 0.35 else SEV_MAJOR
            field_issues.append(
                FieldIssue(
                    "author",
                    sev,
                    "author_mismatch",
                    entry.author_raw,
                    " and ".join(cand.authors),
                    cand.source,
                    msg,
                )
            )
        elif st == "missing_authors":
            msg = f"Missing {len(ac['missing_in_bib'])} author(s) vs {cand.source}: {', '.join(ac['missing_in_bib'][:8])}"
            field_issues.append(
                FieldIssue(
                    "author",
                    SEV_MAJOR,
                    "missing_authors",
                    entry.author_raw,
                    " and ".join(cand.authors),
                    cand.source,
                    msg,
                )
            )
        elif st == "reordered":
            msg = f"Author order differs vs {cand.source}: {', '.join(ac['reordered'][:6])}"
            field_issues.append(
                FieldIssue(
                    "author",
                    SEV_MAJOR,
                    "author_reordered",
                    entry.author_raw,
                    " and ".join(cand.authors),
                    cand.source,
                    msg,
                )
            )
        elif st == "spelling_variant":
            msg = f"Minor author spelling variant vs {cand.source}: {', '.join(ac['spelling_variants'][:5])}"
            field_issues.append(
                FieldIssue(
                    "author",
                    SEV_MINOR,
                    "author_spelling_variant",
                    entry.author_raw,
                    " and ".join(cand.authors),
                    cand.source,
                    msg,
                )
            )

    # 3. Year
    bib_year = extract_year(entry.year)
    if bib_year is not None and cand.year is not None and bib_year != cand.year:
        diff = abs(bib_year - cand.year)
        if is_preprint_candidate(cand) and not is_preprint_entry and 0 < bib_year - cand.year <= 2:
            # Entry cites published venue year, candidate is earlier preprint -> don't report as wrong year!
            pass
        elif cand.source == "arxiv" and is_preprint_entry:
            # For arXiv entry, bib year should match arXiv submission year (published field)
            # Check if bib year matches updated year!
            upd_year = extract_year(cand.raw.get("arxiv_updated", ""))
            if upd_year and bib_year == upd_year:
                field_issues.append(
                    FieldIssue(
                        "year",
                        SEV_MINOR,
                        "year_uses_revision_year",
                        str(bib_year),
                        str(cand.year),
                        cand.source,
                        f"Year {bib_year} matches arXiv revision year ({upd_year}), whereas initial v1 submission was {cand.year}.",
                    )
                )
            else:
                field_issues.append(
                    FieldIssue(
                        "year",
                        SEV_MAJOR,
                        "year_mismatch",
                        str(bib_year),
                        str(cand.year),
                        cand.source,
                        f"Year mismatch vs arXiv: Bib={bib_year} vs arXiv={cand.year}.",
                    )
                )
        else:
            sev = SEV_MAJOR
            note = " (check online-first vs print/conference year)" if diff == 1 else ""
            field_issues.append(
                FieldIssue(
                    "year",
                    sev,
                    "year_mismatch",
                    str(bib_year),
                    str(cand.year),
                    cand.source,
                    f"Year mismatch vs {cand.source}: Bib={bib_year} vs Official={cand.year}{note}.",
                )
            )

    # 4. Venue (strict track check!)
    cand_venue = cand.venue or cand.booktitle or cand.journal
    if entry.venue and cand_venue and not (cand.source == "arxiv" and is_preprint_entry):
        v_ok, v_reason = venues_compatible(entry.venue, cand_venue)
        if not v_ok:
            field_issues.append(
                FieldIssue(
                    "venue",
                    SEV_MAJOR,
                    "venue_mismatch",
                    entry.venue,
                    cand_venue,
                    cand.source,
                    f"Venue mismatch vs {cand.source} ({v_reason}): Bib={entry.venue!r} vs Official={cand_venue!r}",
                )
            )
        elif v_reason == "track_note_neurips_db":
            field_issues.append(
                FieldIssue(
                    "venue",
                    SEV_INFO,
                    "neurips_db_track",
                    entry.venue,
                    cand_venue,
                    cand.source,
                    "Paper is in the NeurIPS Datasets and Benchmarks track (acceptable as NeurIPS, consider noting track).",
                )
            )
    elif entry.venue and not is_preprint_entry and is_preprint_candidate(cand):
        field_issues.append(
            FieldIssue(
                "venue",
                SEV_MAJOR,
                "venue_unconfirmed_only_preprint",
                entry.venue,
                cand_venue or "arXiv",
                cand.source,
                f"Bib claims venue {entry.venue!r}, but only a preprint record was matched!",
            )
        )

    # 5. DOI
    raw_doi = entry.get("doi").strip()
    if raw_doi and cand.doi:
        if normalize_doi(raw_doi) != normalize_doi(cand.doi):
            field_issues.append(
                FieldIssue(
                    "doi",
                    SEV_MAJOR,
                    "doi_mismatch",
                    raw_doi,
                    cand.doi,
                    cand.source,
                    f"DOI mismatch vs {cand.source}: Bib={raw_doi!r} vs Official={cand.doi!r}",
                )
            )
    elif not raw_doi and cand.doi and not is_preprint_entry:
        field_issues.append(
            FieldIssue(
                "doi",
                SEV_ENRICHMENT,
                "missing_doi",
                "",
                cand.doi,
                cand.source,
                f"Official DOI available: {cand.doi}",
            )
        )

    # 6. Pages
    if entry.pages and cand.pages and not pages_equal(entry.pages, cand.pages):
        field_issues.append(
            FieldIssue(
                "pages",
                SEV_MAJOR,
                "pages_mismatch",
                entry.pages,
                cand.pages,
                cand.source,
                f"Pages mismatch vs {cand.source}: Bib={entry.pages!r} vs Official={cand.pages!r}",
            )
        )
    elif not entry.pages and cand.pages and not is_preprint_entry:
        field_issues.append(
            FieldIssue(
                "pages",
                SEV_ENRICHMENT,
                "missing_pages",
                "",
                cand.pages,
                cand.source,
                f"Official pages available: {cand.pages}",
            )
        )

    # 7. Volume / Number
    if entry.volume and cand.volume and entry.volume.strip() != cand.volume.strip():
        field_issues.append(
            FieldIssue(
                "volume",
                SEV_MAJOR,
                "volume_mismatch",
                entry.volume,
                cand.volume,
                cand.source,
                f"Volume mismatch vs {cand.source}: Bib={entry.volume!r} vs Official={cand.volume!r}",
            )
        )
    if entry.number and cand.number and entry.number.strip() != cand.number.strip():
        field_issues.append(
            FieldIssue(
                "number",
                SEV_MAJOR,
                "number_mismatch",
                entry.number,
                cand.number,
                cand.source,
                f"Issue/number mismatch vs {cand.source}: Bib={entry.number!r} vs Official={cand.number!r}",
            )
        )


def _entry_ids(entry: BibEntry) -> dict[str, str]:
    return {
        "doi": entry.doi,
        "arxiv_id": entry.arxiv_id,
        "arxiv_version": entry.arxiv_version,
        "acl_id": entry.acl_id,
        "openreview_id": entry.openreview_id,
        "pmid": entry.pmid,
        "url": entry.url,
    }
