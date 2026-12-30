"""Multi-source academic metadata providers for bib-checker.

Integrates:
- ACL Anthology direct .bib lookup & volume index (authoritative up through 2026+)
- arXiv Atom API (with journal_ref, doi, version tracking, v1 vs latest) & abs fallback
- DataCite (arXiv DOI fallback)
- Crossref (DOI lookup, bibliographic search, Retraction Watch updated-by notices)
- OpenReview API v2 & v1 (includes dblp.org/-/record mirrors, catches rejected/withdrawn!)
- Europe PMC & PubMed E-utilities (essential for medical/biomedical surveys)
- Official proceedings sites (NeurIPS, ICLR, ICML/PMLR, CVPR/ICCV, ECCV, JMLR)
- OpenAlex (DOI lookup; title search enabled when OPENALEX_API_KEY is set)
- Semantic Scholar (enabled when S2_API_KEY / SEMANTIC_SCHOLAR_API_KEY is set)
- Direct URL & GitHub repository verification
"""

from __future__ import annotations

import html
import os
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote, urlencode

from .cache import RateLimitedHTTPCache
from .matching import (
    canonical_venue,
    decode_latex,
    extract_year,
    is_preprint_venue,
    normalize_text,
    title_similarity,
)
from .models import BibEntry, Candidate
from .parser import extract_arxiv_from_text, extract_doi, normalize_doi, parse_bib_text_single

_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}


def _html_meta(text: str) -> dict[str, list[str]]:
    meta: dict[str, list[str]] = {}
    for m in re.finditer(r"<meta\s+([^>]+)>", text, re.IGNORECASE | re.DOTALL):
        attrs_raw = m.group(1)
        attrs = dict(
            (k.lower(), html.unescape(v1 or v2 or v3))
            for k, v1, v2, v3 in re.findall(
                r'([a-zA-Z_:\-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))',
                attrs_raw,
            )
        )
        name = (attrs.get("name") or attrs.get("property") or "").lower().strip()
        content = (attrs.get("content") or "").strip()
        if name and content:
            meta.setdefault(name, []).append(content)
    return meta


def _strip_html(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _editorial_notice_from_updated_by(updated_by: Any) -> dict[str, str] | None:
    if not isinstance(updated_by, list):
        return None
    norm = [
        {
            "type": re.sub(r"[^a-z]+", "_", str(u.get("type", "")).lower()).strip("_"),
            "doi": str(u.get("DOI", "")),
            "label": str(u.get("label", "")),
        }
        for u in updated_by
        if isinstance(u, Mapping)
    ]
    for u in norm:
        if u["type"] in {"retraction", "withdrawal", "removal"}:
            return {"kind": "retracted", "doi": u["doi"], "label": u["label"]}
    for u in norm:
        if u["type"] == "expression_of_concern":
            return {"kind": "concern", "doi": u["doi"], "label": u["label"]}
    return None


def _crossref_year(item: Mapping[str, Any]) -> int | None:
    # Prefer published-print / issued / published / published-online
    for field in ("published-print", "issued", "published", "published-online", "created"):
        obj = item.get(field)
        if isinstance(obj, Mapping):
            dp = obj.get("date-parts")
            if isinstance(dp, list) and dp and isinstance(dp[0], list) and dp[0]:
                try:
                    return int(dp[0][0])
                except (ValueError, TypeError):
                    pass
    return None


def _sort_candidates_by_title(query_title: str, cands: list[Candidate]) -> list[Candidate]:
    return sorted(cands, key=lambda c: title_similarity(query_title, c.title), reverse=True)


class ProviderHub:
    """Unified provider facade sharing one RateLimitedHTTPCache."""

    def __init__(
        self,
        http: RateLimitedHTTPCache,
        *,
        openalex_api_key: str | None = None,
        s2_api_key: str | None = None,
        github_token: str | None = None,
    ) -> None:
        self.http = http
        self.openalex_api_key = openalex_api_key or os.environ.get("OPENALEX_API_KEY") or ""
        self.s2_api_key = (
            s2_api_key
            or os.environ.get("SEMANTIC_SCHOLAR_API_KEY")
            or os.environ.get("S2_API_KEY")
            or ""
        )
        self.github_token = github_token or os.environ.get("GITHUB_TOKEN") or ""
        self._acl_vol_cache: dict[str, list[Candidate]] = {}

    # ------------------------------------------------------------------ #
    # 1. ACL Anthology direct .bib lookup (exact ground truth!)
    # ------------------------------------------------------------------ #
    def fetch_acl_anthology_by_id(self, acl_id: str) -> Candidate | None:
        aid = acl_id.strip("/")
        if not aid:
            return None
        url = f"https://aclanthology.org/{quote(aid, safe='.-_')}.bib"
        resp = self.http.get(url, accept="text/plain, text/x-bibtex, */*")
        if resp.status == 404:
            return None
        if resp.status != 200:
            raise RuntimeError(f"ACL Anthology HTTP {resp.status} for {aid}")
        fields = parse_bib_text_single(resp.text())
        if not fields or not fields.get("title"):
            return None
        from .matching import split_authors

        venue = fields.get("booktitle") or fields.get("journal") or ""
        doi = normalize_doi(fields.get("doi", "")) if fields.get("doi") else ""
        return Candidate(
            source="acl_anthology",
            title=fields.get("title", ""),
            authors=split_authors(fields.get("author", "")),
            year=extract_year(fields.get("year")),
            venue=venue,
            booktitle=fields.get("booktitle", ""),
            journal=fields.get("journal", ""),
            pages=fields.get("pages", ""),
            volume=fields.get("volume", ""),
            number=fields.get("number", ""),
            publisher=fields.get("publisher", ""),
            doi=doi,
            acl_id=aid,
            url=fields.get("url") or f"https://aclanthology.org/{aid}/",
            identifier=aid,
            is_preprint=False,
            is_authoritative=True,
            editorial_status="accepted",
            entry_type=fields.get("_entry_type", "inproceedings"),
            raw={"acl_bib_key": fields.get("_key", "")},
        )

    # ------------------------------------------------------------------ #
    # 2. arXiv Atom API (with journal_ref, doi, v1 vs latest) + abs fallback
    # ------------------------------------------------------------------ #
    def fetch_arxiv_by_id(self, arxiv_id: str) -> list[Candidate]:
        aid = re.sub(r"v\d+$", "", arxiv_id.strip(), flags=re.I).lower()
        if not aid:
            return []
        url = f"https://export.arxiv.org/api/query?{urlencode({'id_list': f'{aid},{aid}v1', 'max_results': 2})}"
        try:
            resp = self.http.get(url, accept="application/atom+xml")
            if resp.status == 200:
                cands = self._parse_arxiv_atom(resp.text(), requested_id=aid)
                if cands:
                    return cands
        except Exception:
            pass
        # Fallback: arXiv abs HTML page (citation_* meta tags)
        c = self._fetch_arxiv_abs(aid)
        return [c] if c else []

    def batch_prefetch_arxiv(
        self, arxiv_ids: Sequence[str], chunk_size: int = 20
    ) -> dict[str, list[Candidate]]:
        clean = sorted(
            {re.sub(r"v\d+$", "", a.strip(), flags=re.I).lower() for a in arxiv_ids if a}
        )
        out: dict[str, list[Candidate]] = {}
        for i in range(0, len(clean), chunk_size):
            batch = clean[i : i + chunk_size]
            id_list = ",".join(batch)
            url = f"https://export.arxiv.org/api/query?{urlencode({'id_list': id_list, 'max_results': len(batch) + 5})}"
            try:
                resp = self.http.get(url, accept="application/atom+xml", timeout=30.0)
                if resp.status == 200:
                    for c in self._parse_arxiv_atom(resp.text()):
                        if c.arxiv_id:
                            out.setdefault(c.arxiv_id.lower(), []).append(c)
            except Exception:
                continue
        return out

    def _parse_arxiv_atom(self, xml_text: str, requested_id: str = "") -> list[Candidate]:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return []
        out: list[Candidate] = []
        for elem in root.findall("atom:entry", _ATOM_NS):
            id_text = (elem.findtext("atom:id", "", _ATOM_NS) or "").strip()
            title = re.sub(r"\s+", " ", (elem.findtext("atom:title", "", _ATOM_NS) or "")).strip()
            if not title or title.lower() == "error":
                continue
            authors = [
                re.sub(r"\s+", " ", (a.findtext("atom:name", "", _ATOM_NS) or "")).strip()
                for a in elem.findall("atom:author", _ATOM_NS)
            ]
            authors = [a for a in authors if a]
            published = (elem.findtext("atom:published", "", _ATOM_NS) or "").strip()
            updated = (elem.findtext("atom:updated", "", _ATOM_NS) or "").strip()
            doi = normalize_doi(elem.findtext("arxiv:doi", "", _ATOM_NS) or "")
            jref = re.sub(
                r"\s+", " ", (elem.findtext("arxiv:journal_ref", "", _ATOM_NS) or "")
            ).strip()
            comment = re.sub(
                r"\s+", " ", (elem.findtext("arxiv:comment", "", _ATOM_NS) or "")
            ).strip()
            aid, aver = extract_arxiv_from_text(id_text, needs_marker=False)
            if not aid:
                aid = requested_id
            aid = aid.lower()
            out.append(
                Candidate(
                    source="arxiv",
                    title=title,
                    authors=authors,
                    year=extract_year(published),
                    venue=jref or "arXiv",
                    journal=jref or "arXiv",
                    doi=doi if not doi.startswith("10.48550/arxiv") else "",
                    arxiv_id=aid,
                    arxiv_version=aver,
                    url=f"https://arxiv.org/abs/{aid}",
                    identifier=aid,
                    is_preprint=True,
                    is_authoritative=True,
                    entry_type="article",
                    raw={
                        "arxiv_published": published,
                        "arxiv_updated": updated,
                        "arxiv_journal_ref": jref,
                        "arxiv_comment": comment,
                        "arxiv_doi": doi,
                    },
                )
            )
        return out

    def _fetch_arxiv_abs(self, arxiv_id: str) -> Candidate | None:
        url = f"https://arxiv.org/abs/{quote(arxiv_id, safe='/')}"
        resp = self.http.get(url, accept="text/html")
        if resp.status != 200:
            return None
        text = resp.text()
        meta = _html_meta(text)
        title = (meta.get("citation_title") or [""])[0]
        if not title:
            return None
        authors = meta.get("citation_author") or []
        date = (meta.get("citation_date") or meta.get("citation_online_date") or [""])[0]
        doi_raw = (meta.get("citation_doi") or [""])[0]
        doi = normalize_doi(doi_raw) if doi_raw else ""
        if doi.startswith("10.48550/arxiv"):
            doi = ""
        # Check Comments & Journal-ref table cells
        jref_m = re.search(r"tablecell\s+jref[^>]*>(.*?)</td>", text, re.I | re.S)
        jref = _strip_html(jref_m.group(1)) if jref_m else ""
        comm_m = re.search(r"tablecell\s+comments[^>]*>(.*?)</td>", text, re.I | re.S)
        comm = _strip_html(comm_m.group(1)) if comm_m else ""
        ver_nums = re.findall(r"\[v(\d+)\]", text)
        latest_ver = f"v{max(int(v) for v in ver_nums)}" if ver_nums else ""
        return Candidate(
            source="arxiv",
            title=title,
            authors=authors,
            year=extract_year(date),
            venue=jref or "arXiv",
            journal=jref or "arXiv",
            doi=doi,
            arxiv_id=arxiv_id.lower(),
            arxiv_version=latest_ver,
            url=f"https://arxiv.org/abs/{arxiv_id}",
            identifier=arxiv_id.lower(),
            is_preprint=True,
            is_authoritative=True,
            entry_type="article",
            raw={"arxiv_journal_ref": jref, "arxiv_comment": comm, "arxiv_doi": doi_raw},
        )

    # ------------------------------------------------------------------ #
    # 3. DataCite fallback for arXiv DOIs
    # ------------------------------------------------------------------ #
    def fetch_datacite_arxiv(self, arxiv_id: str) -> Candidate | None:
        aid = re.sub(r"v\d+$", "", arxiv_id.strip(), flags=re.I).lower()
        doi = f"10.48550/arxiv.{aid}"
        status, data = self.http.get_json(f"https://api.datacite.org/dois/{quote(doi, safe='')}")
        if status != 200 or not isinstance(data, dict):
            return None
        attrs = (data.get("data") or {}).get("attributes") or {}
        titles = attrs.get("titles") or []
        title = titles[0].get("title", "") if titles else ""
        if not title:
            return None
        authors = [
            str(c.get("name", "")).strip() for c in attrs.get("creators") or [] if c.get("name")
        ]
        return Candidate(
            source="datacite",
            title=title,
            authors=authors,
            year=extract_year(attrs.get("publicationYear")),
            venue=str(attrs.get("publisher") or "arXiv"),
            arxiv_id=aid,
            url=str(attrs.get("url") or f"https://arxiv.org/abs/{aid}"),
            identifier=aid,
            is_preprint=True,
            raw={},
        )

    # ------------------------------------------------------------------ #
    # 4. Crossref (DOI lookup, title search, Retraction Watch!)
    # ------------------------------------------------------------------ #
    def fetch_crossref_by_doi(self, doi: str) -> Candidate | None:
        d = normalize_doi(doi)
        if not d:
            return None
        status, data = self.http.get_json(f"https://api.crossref.org/works/{quote(d, safe='')}")
        if status != 200 or not isinstance(data, dict):
            return None
        msg = data.get("message")
        if not isinstance(msg, dict) or not msg.get("title"):
            return None
        return self._crossref_item_to_candidate(msg)

    def search_crossref(self, title: str, first_author: str = "", rows: int = 6) -> list[Candidate]:
        clean_title = decode_latex(title)
        if not clean_title:
            return []
        params: dict[str, Any] = {
            "query.title": clean_title,
            "rows": rows,
            "select": "DOI,title,author,published,published-print,published-online,issued,created,URL,container-title,volume,issue,page,publisher,type,updated-by",
        }
        if first_author:
            params["query.author"] = decode_latex(first_author)
        status, data = self.http.get_json(f"https://api.crossref.org/works?{urlencode(params)}")
        if status != 200 or not isinstance(data, dict):
            return []
        items = (data.get("message") or {}).get("items") or []
        return _sort_candidates_by_title(
            clean_title, [self._crossref_item_to_candidate(it) for it in items if it.get("title")]
        )

    def fetch_editorial_notices_batch(
        self, dois: Sequence[str], batch_size: int = 35
    ) -> dict[str, dict[str, str]]:
        """Batch-check Retraction Watch notices via Crossref updated-by."""
        clean = sorted(
            {
                normalize_doi(d)
                for d in dois
                if d and "," not in d and not normalize_doi(d).startswith("10.48550/")
            }
        )
        notices: dict[str, dict[str, str]] = {}
        for i in range(0, len(clean), batch_size):
            batch = clean[i : i + batch_size]
            params = {
                "filter": ",".join(f"doi:{d}" for d in batch),
                "rows": len(batch),
                "select": "DOI,updated-by",
            }
            try:
                status, data = self.http.get_json(
                    f"https://api.crossref.org/works?{urlencode(params)}"
                )
                if status != 200 or not isinstance(data, dict):
                    continue
                for item in (data.get("message") or {}).get("items") or []:
                    notice = _editorial_notice_from_updated_by(item.get("updated-by"))
                    if notice and item.get("DOI"):
                        notices[normalize_doi(item["DOI"])] = notice
            except Exception:
                continue
        return notices

    def _crossref_item_to_candidate(self, item: Mapping[str, Any]) -> Candidate:
        titles = item.get("title") or [""]
        title = html.unescape(str(titles[0] if isinstance(titles, list) else titles)).strip()
        container = item.get("container-title") or [""]
        venue = html.unescape(
            str(container[0] if isinstance(container, list) else container)
        ).strip()
        authors = []
        for a in item.get("author") or []:
            if a.get("name"):
                authors.append(str(a["name"]).strip())
            else:
                full = " ".join(p for p in (a.get("given"), a.get("family")) if p).strip()
                if full:
                    authors.append(full)
        doi = normalize_doi(str(item.get("DOI") or ""))
        ctype = str(item.get("type") or "").lower()
        is_pre = (
            ctype == "posted-content"
            or is_preprint_venue(venue)
            or doi.startswith("10.48550/arxiv")
            or "preprints" in doi
        )
        acl_id = ""
        if "10.18653/v1/" in doi:
            acl_id = doi.split("10.18653/v1/", 1)[1]
        notice = _editorial_notice_from_updated_by(item.get("updated-by"))
        etype = (
            "inproceedings"
            if ctype == "proceedings-article"
            else ("article" if ctype == "journal-article" else "")
        )
        return Candidate(
            source="crossref",
            title=title,
            authors=authors,
            year=_crossref_year(item),
            venue=venue,
            booktitle=venue if ctype == "proceedings-article" else "",
            journal=venue if ctype == "journal-article" else "",
            pages=str(item.get("page") or ""),
            volume=str(item.get("volume") or ""),
            number=str(item.get("issue") or ""),
            publisher=str(item.get("publisher") or ""),
            doi=doi if not doi.startswith("10.48550/arxiv") else "",
            acl_id=acl_id,
            url=str(item.get("URL") or (f"https://doi.org/{doi}" if doi else "")),
            identifier=doi,
            is_preprint=is_pre,
            is_authoritative=not is_pre and ctype in {"journal-article", "proceedings-article"},
            editorial_status=notice["kind"] if notice else "",
            entry_type=etype,
            raw={"crossref_type": ctype, "updated_by": notice}
            if notice
            else {"crossref_type": ctype},
        )

    # ------------------------------------------------------------------ #
    # 5. OpenReview API v2 & v1 (includes dblp.org/-/record mirrors!)
    # ------------------------------------------------------------------ #
    def fetch_openreview_by_id(self, forum_id: str) -> Candidate | None:
        fid = forum_id.strip()
        if not fid:
            return None
        saw_403 = False
        last_err: Exception | None = None
        for api_ver, base in (
            ("v2", "https://api2.openreview.net/notes"),
            ("v1", "https://api.openreview.net/notes"),
        ):
            try:
                status, data = self.http.get_json(
                    f"{base}?{urlencode({'id': fid})}", allow_statuses=(200, 403, 404)
                )
                if status == 403:
                    saw_403 = True
                    continue
                if status == 200 and isinstance(data, dict):
                    notes = data.get("notes") or []
                    if notes:
                        return self._openreview_note_to_candidate(notes[0], api_ver)
            except Exception as exc:
                last_err = exc
                continue
        if saw_403:
            raise RuntimeError(
                "OpenReview /notes?id= returned HTTP 403 (endpoint restricted; verify via /notes/search)"
            )
        if last_err:
            raise last_err
        return None

    def search_openreview(
        self, title: str, *, include_v1_dblp: bool = True, limit: int = 8
    ) -> list[Candidate]:
        clean_title = decode_latex(title)
        if not clean_title:
            return []
        cands: list[Candidate] = []
        # v2 covers ICLR 2024+, NeurIPS 2023+, COLM 2024+, TMLR, etc.
        try:
            status, data = self.http.get_json(
                f"https://api2.openreview.net/notes/search?{urlencode({'term': clean_title, 'limit': limit})}"
            )
            if status == 200 and isinstance(data, dict):
                for note in data.get("notes") or []:
                    c = self._openreview_note_to_candidate(note, "v2")
                    if c:
                        cands.append(c)
        except Exception:
            pass
        # v1 includes dblp.org/-/record mirrors AND older ICLR/NeurIPS/TMLR notes!
        if include_v1_dblp:
            try:
                status, data = self.http.get_json(
                    f"https://api.openreview.net/notes/search?{urlencode({'term': clean_title, 'limit': limit})}"
                )
                if status == 200 and isinstance(data, dict):
                    for note in data.get("notes") or []:
                        c = self._openreview_note_to_candidate(note, "v1")
                        if c:
                            cands.append(c)
            except Exception:
                pass
        return _sort_candidates_by_title(clean_title, cands)

    def _openreview_note_to_candidate(
        self, note: Mapping[str, Any], api_ver: str
    ) -> Candidate | None:
        content = note.get("content") or {}

        def val(k: str) -> Any:
            v = content.get(k)
            if isinstance(v, Mapping) and "value" in v:
                return v["value"]
            return v

        title = str(val("title") or "").strip()
        if not title:
            return None
        authors_raw = val("authors") or []
        authors = (
            [str(a).strip() for a in authors_raw if str(a).strip()]
            if isinstance(authors_raw, list)
            else []
        )
        venue = str(val("venue") or "").strip()
        venueid = str(val("venueid") or note.get("venueid") or "").strip()
        invitation = str(note.get("invitation") or (note.get("invitations") or [""])[0] or "")
        is_dblp_mirror = "dblp.org/-/record" in invitation.lower()
        year = extract_year(val("year")) or extract_year(venue) or extract_year(venueid)
        if not year:
            ts = note.get("pdate") or note.get("cdate")
            if isinstance(ts, (int, float)) and ts > 1e11:
                from datetime import datetime, timezone

                year = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).year

        vl = f"{venue} {venueid}".lower()
        ed_status = ""
        is_pre = False
        if "withdrawn" in vl:
            ed_status, is_pre = "withdrawn", True
        elif "desk rejected" in vl or "desk_reject" in vl:
            ed_status, is_pre = "desk_rejected", True
        elif "rejected" in vl or "reject" in vl:
            ed_status, is_pre = "rejected", True
        elif "submitted to" in vl or "submission" in vl:
            ed_status, is_pre = "submitted", True
        elif is_dblp_mirror and re.search(r"\bcorr\b", vl):
            ed_status, is_pre = "preprint", True
        elif "workshop" in vl:
            ed_status, is_pre = "workshop", False
        elif (
            venue
            and not re.search(r"corr|arxiv", vl)
            and any(
                m in vl
                for m in (
                    "iclr",
                    "neurips",
                    "icml",
                    "acl",
                    "emnlp",
                    "naacl",
                    "eacl",
                    "colm",
                    "tmlr",
                    "cvpr",
                    "iccv",
                    "eccv",
                    "aaai",
                    "ijcai",
                    "poster",
                    "oral",
                    "spotlight",
                    "accepted",
                    "published",
                )
            )
        ):
            ed_status, is_pre = "accepted", False
        # Clean DBLP mirror venue like "ICLR 2025" or "CoRR 2024"
        src_name = "openreview_dblp" if is_dblp_mirror else "openreview"
        fid = str(note.get("forum") or note.get("id") or "")
        url = (
            f"https://openreview.net/forum?id={fid}"
            if (fid and not is_dblp_mirror)
            else str(val("ee") or f"https://openreview.net/forum?id={fid}")
        )
        doi = extract_doi(str(val("doi") or val("ee") or ""))
        arxiv_id, _ = extract_arxiv_from_text(
            str(val("ee") or val("url") or val("venue") or ""), needs_marker=True
        )
        # Note TMLR venue text formatting
        canon = canonical_venue(venue)
        is_journal = canon in {"tmlr", "jmlr"}
        return Candidate(
            source=src_name,
            title=title,
            authors=authors,
            year=year,
            venue=venue or venueid,
            journal=venue if is_journal else "",
            booktitle=venue if not is_journal and not is_pre else "",
            doi=doi if not doi.startswith("10.48550/arxiv") else "",
            arxiv_id=arxiv_id.lower(),
            openreview_id="" if is_dblp_mirror else fid,
            url=url,
            identifier=doi or fid,
            is_preprint=is_pre,
            is_authoritative=(ed_status == "accepted" or (is_dblp_mirror and not is_pre)),
            editorial_status=ed_status,
            entry_type="article" if is_journal else ("inproceedings" if not is_pre else ""),
            raw={
                "openreview_venue": venue,
                "openreview_venueid": venueid,
                "invitation": invitation,
                "api_ver": api_ver,
            },
        )

    # ------------------------------------------------------------------ #
    # 6. Europe PMC & PubMed E-utilities (medical/biomedical papers!)
    # ------------------------------------------------------------------ #
    def search_europepmc(self, title: str, doi: str = "", page_size: int = 5) -> list[Candidate]:
        clean_title = decode_latex(title)
        query = f'DOI:"{doi}"' if doi else f'TITLE:"{clean_title.replace(chr(34), " ")}"'
        url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/search?{urlencode({'query': query, 'format': 'json', 'pageSize': page_size, 'resultType': 'core'})}"
        status, data = self.http.get_json(url)
        if status != 200 or not isinstance(data, dict):
            return []
        results = (data.get("resultList") or {}).get("result") or []
        cands: list[Candidate] = []
        for r in results:
            t = str(r.get("title") or "").rstrip(".").strip()
            if not t:
                continue
            authors_raw = []
            al = (r.get("authorList") or {}).get("author") or []
            for a in al:
                fn = a.get("fullName") or " ".join(
                    p for p in (a.get("firstName"), a.get("lastName")) if p
                )
                if fn:
                    authors_raw.append(fn.strip())
            if not authors_raw and r.get("authorString"):
                authors_raw = [
                    x.strip() for x in str(r["authorString"]).rstrip(".").split(",") if x.strip()
                ]
            ji = (r.get("journalInfo") or {}).get("journal") or {}
            venue = str(
                ji.get("title")
                or r.get("journalTitle")
                or r.get("bookOrReportDetails", {}).get("publisher")
                or ""
            ).strip()
            rdoi = normalize_doi(str(r.get("doi") or ""))
            src = str(r.get("source") or "").upper()
            is_pre = src == "PPR" or is_preprint_venue(venue)
            cands.append(
                Candidate(
                    source="europepmc",
                    title=t,
                    authors=authors_raw,
                    year=extract_year(r.get("pubYear")),
                    venue=venue,
                    journal=venue if not is_pre else "",
                    pages=str(r.get("pageInfo") or ""),
                    volume=str((r.get("journalInfo") or {}).get("volume") or ""),
                    number=str((r.get("journalInfo") or {}).get("issue") or ""),
                    doi=rdoi if not rdoi.startswith("10.48550/arxiv") else "",
                    url=f"https://doi.org/{rdoi}"
                    if rdoi
                    else (f"https://pubmed.ncbi.nlm.nih.gov/{r['pmid']}/" if r.get("pmid") else ""),
                    identifier=str(r.get("pmid") or rdoi or r.get("id") or ""),
                    is_preprint=is_pre,
                    is_authoritative=not is_pre and bool(venue),
                    entry_type="article",
                    raw={"pmid": r.get("pmid", ""), "epmc_source": src},
                )
            )
        return _sort_candidates_by_title(title, cands)

    def fetch_pubmed_by_pmid(self, pmid: str) -> Candidate | None:
        status, data = self.http.get_json(
            f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?{urlencode({'db': 'pubmed', 'id': pmid, 'retmode': 'json'})}"
        )
        if status != 200 or not isinstance(data, dict):
            return None
        rec = (data.get("result") or {}).get(pmid)
        if not isinstance(rec, dict) or not rec.get("title"):
            return None
        authors = [
            str(a.get("name", "")).strip() for a in rec.get("authors") or [] if a.get("name")
        ]
        doi = ""
        for aid in rec.get("articleids") or []:
            if aid.get("idtype") == "doi":
                doi = normalize_doi(aid.get("value", ""))
        return Candidate(
            source="pubmed",
            title=html.unescape(str(rec["title"])).rstrip(".").strip(),
            authors=authors,
            year=extract_year(rec.get("pubdate")),
            venue=str(rec.get("fulljournalname") or rec.get("source") or ""),
            journal=str(rec.get("fulljournalname") or rec.get("source") or ""),
            pages=str(rec.get("pages") or ""),
            volume=str(rec.get("volume") or ""),
            number=str(rec.get("issue") or ""),
            doi=doi,
            url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
            identifier=pmid,
            is_preprint=False,
            is_authoritative=True,
            entry_type="article",
            raw={"pmid": pmid},
        )

    # ------------------------------------------------------------------ #
    # 7. OpenAlex & Semantic Scholar (API key sent via header, never logged)
    # ------------------------------------------------------------------ #
    def _openalex_headers(self) -> dict[str, str] | None:
        if self.openalex_api_key:
            return {"Authorization": f"Bearer {self.openalex_api_key}"}
        return None

    def fetch_openalex_by_doi(self, doi: str) -> Candidate | None:
        d = normalize_doi(doi)
        if not d:
            return None
        url = f"https://api.openalex.org/works/https://doi.org/{quote(d, safe='')}"
        status, data = self.http.get_json(url, headers=self._openalex_headers())
        if status != 200 or not isinstance(data, dict):
            return None
        return self._openalex_to_candidate(data)

    def fetch_openalex_by_arxiv(self, arxiv_id: str) -> Candidate | None:
        """Resolve an arXiv ID via OpenAlex DataCite DOI to discover published upgrades (even if renamed!) and retractions."""
        aid = re.sub(r"v\d+$", "", arxiv_id.strip(), flags=re.I).lower()
        if not aid:
            return None
        url = f"https://api.openalex.org/works/https://doi.org/10.48550/arXiv.{quote(aid, safe='')}"
        status, data = self.http.get_json(url, headers=self._openalex_headers())
        if status != 200 or not isinstance(data, dict):
            return None
        return self._openalex_to_candidate(data, requested_arxiv_id=aid)

    def search_openalex(self, title: str, *, per_page: int = 5) -> list[Candidate]:
        clean_title = decode_latex(title)
        if not self.openalex_api_key or not clean_title:
            return []
        params = {
            "search": clean_title,
            "per-page": per_page,
            "select": "id,display_name,publication_year,authorships,doi,ids,primary_location,locations,biblio,type,is_retracted",
        }
        status, data = self.http.get_json(
            f"https://api.openalex.org/works?{urlencode(params)}",
            headers=self._openalex_headers(),
        )
        if status != 200 or not isinstance(data, dict):
            return []
        return _sort_candidates_by_title(
            clean_title, [self._openalex_to_candidate(it) for it in data.get("results") or []]
        )

    def _openalex_to_candidate(
        self, item: Mapping[str, Any], requested_arxiv_id: str = ""
    ) -> Candidate:
        loc = item.get("primary_location") or {}
        src = loc.get("source") or {}
        venue = str(src.get("display_name") or "")
        doi = normalize_doi(str(item.get("doi") or ""))
        landing_url = str(loc.get("landing_page_url") or "")
        src_type = str(src.get("type") or "").lower()
        is_repo = src_type == "repository" or any(
            m in venue.lower()
            for m in (
                "arxiv",
                "zenodo",
                "medrxiv",
                "biorxiv",
                "research square",
                "ssrn",
                "preprints.org",
                "osf",
                "hal ",
                "chemrxiv",
                "techrxiv",
                "philarchive",
                "repec",
                "pubmed central",
                "europe pmc",
            )
        )
        is_pre = (
            (item.get("type") == "preprint")
            or is_preprint_venue(venue)
            or is_repo
            or doi.startswith("10.48550/arxiv")
        )

        # If primary_location is a repository/preprint, scan secondary `locations` for a peer-reviewed journal/conference!
        if is_pre:
            for alt in item.get("locations") or []:
                asrc = alt.get("source") or {}
                avenue = str(asrc.get("display_name") or "")
                atype = str(asrc.get("type") or "").lower()
                adoi = normalize_doi(str(alt.get("doi") or ""))
                if not avenue:
                    continue
                if (
                    atype in ("journal", "conference")
                    and not is_preprint_venue(avenue)
                    and not any(
                        m in avenue.lower()
                        for m in (
                            "arxiv",
                            "zenodo",
                            "medrxiv",
                            "biorxiv",
                            "research square",
                            "ssrn",
                            "preprints.org",
                            "osf",
                            "corr",
                        )
                    )
                ):
                    loc = alt
                    src = asrc
                    venue = avenue
                    landing_url = str(alt.get("landing_page_url") or "")
                    if adoi and not adoi.startswith("10.48550/"):
                        doi = adoi
                    is_pre = False
                    break

        biblio = item.get("biblio") or {}
        pages = ""
        if biblio.get("first_page"):
            fp, lp = biblio["first_page"], biblio.get("last_page")
            pages = f"{fp}--{lp}" if lp and lp != fp else str(fp)
        authors = [
            str(
                a.get("raw_author_name") or (a.get("author") or {}).get("display_name") or ""
            ).strip()
            for a in item.get("authorships") or []
        ]
        authors = [a for a in authors if a]
        ids = item.get("ids") or {}
        arxiv_found = requested_arxiv_id
        if not arxiv_found:
            for u in (ids.get("arxiv"), landing_url, item.get("doi")):
                ax, _ = extract_arxiv_from_text(str(u or ""), needs_marker=True)
                if ax:
                    arxiv_found = ax.lower()
                    break
        retracted = bool(item.get("is_retracted"))
        acl_id = ""
        if "10.18653/" in doi:
            m_acl = re.search(r"10\.18653/(?:v1/)?([A-Za-z0-9.\-_]+)", doi, re.I)
            if m_acl:
                acl_id = m_acl.group(1)
        elif "aclanthology.org/" in landing_url.lower():
            m_acl = re.search(r"aclanthology\.org/([A-Za-z0-9.\-_]+)", landing_url, re.I)
            if m_acl:
                acl_id = m_acl.group(1)
        clean_doi = doi if (doi and not doi.startswith("10.48550/arxiv")) else ""
        src_is_conf = str(src.get("type") or "").lower() == "conference"
        return Candidate(
            source="openalex",
            title=str(item.get("display_name") or item.get("title") or ""),
            authors=authors,
            year=extract_year(item.get("publication_year")),
            venue=venue,
            booktitle=venue if src_is_conf else "",
            journal=venue if (not src_is_conf and not is_pre and venue) else "",
            pages=pages,
            volume=str(biblio.get("volume") or ""),
            number=str(biblio.get("issue") or ""),
            doi=clean_doi,
            arxiv_id=arxiv_found,
            acl_id=acl_id,
            url=landing_url
            or (f"https://doi.org/{clean_doi}" if clean_doi else str(item.get("id") or "")),
            identifier=clean_doi or str(item.get("id") or ""),
            is_preprint=is_pre,
            is_authoritative=not is_pre and bool(venue),
            editorial_status="retracted" if retracted else "",
            entry_type="inproceedings" if src_is_conf else ("article" if not is_pre else ""),
            raw={
                "openalex_id": str(item.get("id") or ""),
                "is_retracted": retracted,
                "source_type": str(src.get("type") or ""),
                "openalex_work_type": str(item.get("type") or ""),
            },
        )

    _S2_FIELDS = "title,authors,year,venue,publicationVenue,externalIds,journal,url"

    def _s2_headers(self) -> dict[str, str]:
        return {"x-api-key": self.s2_api_key} if self.s2_api_key else {}

    def _s2_item_to_candidate(
        self, item: Mapping[str, Any], requested_key: str = ""
    ) -> Candidate | None:
        title = str(item.get("title") or "").strip()
        if not title:
            return None
        ext = item.get("externalIds") or {}
        pv = item.get("publicationVenue") or {}
        jr = item.get("journal") or {}
        venue = str(pv.get("name") or item.get("venue") or jr.get("name") or "").strip()
        doi = normalize_doi(str(ext.get("DOI") or ""))
        arxiv_id = re.sub(r"v\d+$", "", str(ext.get("ArXiv") or "").strip(), flags=re.I).lower()
        acl_id = str(ext.get("ACL") or "").strip()
        if not acl_id and "10.18653/" in doi:
            m_acl = re.search(r"10\.18653/(?:v1/)?([A-Za-z0-9.\-_]+)", doi, re.I)
            if m_acl:
                acl_id = m_acl.group(1)
        dblp_id = str(ext.get("DBLP") or "").strip()
        pmid = str(ext.get("PubMed") or "").strip()
        pages = str(jr.get("pages") or "").strip()
        volume = str(jr.get("volume") or "").strip()
        is_pre = (
            not venue
            or is_preprint_venue(venue)
            or (
                dblp_id.lower().startswith("journals/corr/")
                and (not venue or "arxiv" in venue.lower())
            )
        )
        pv_type = str(pv.get("type") or "").lower()
        is_conf = pv_type == "conference" or any(
            m in venue.lower()
            for m in (
                "conference",
                "proceedings",
                "symposium",
                "workshop",
                "findings",
                "neurips",
                "icml",
                "iclr",
                "cvpr",
                "iccv",
                "eccv",
                "aaai",
                "ijcai",
                "acl",
                "emnlp",
                "naacl",
                "eacl",
            )
        )
        clean_doi = doi if (doi and not doi.startswith("10.48550/arxiv")) else ""
        return Candidate(
            source="semanticscholar",
            title=title,
            authors=[
                str(a.get("name", "")).strip() for a in item.get("authors") or [] if a.get("name")
            ],
            year=extract_year(item.get("year")),
            venue=venue,
            booktitle=venue if (not is_pre and is_conf) else "",
            journal=venue if (not is_pre and not is_conf) else "",
            pages=pages,
            volume=volume,
            doi=clean_doi,
            arxiv_id=arxiv_id,
            acl_id=acl_id,
            url=str(item.get("url") or (f"https://doi.org/{clean_doi}" if clean_doi else "")),
            identifier=clean_doi or acl_id or arxiv_id or pmid or str(item.get("paperId") or ""),
            is_preprint=is_pre,
            is_authoritative=not is_pre and bool(venue),
            entry_type="inproceedings"
            if (not is_pre and is_conf)
            else ("article" if not is_pre else ""),
            raw={
                "s2_paper_id": str(item.get("paperId") or ""),
                "s2_dblp": dblp_id,
                "s2_pmid": pmid,
                "s2_requested": requested_key,
            },
        )

    def fetch_s2_by_id(self, identifier: str) -> Candidate | None:
        if not self.s2_api_key:
            return None
        url = f"https://api.semanticscholar.org/graph/v1/paper/{quote(identifier, safe=':/')}?{urlencode({'fields': self._S2_FIELDS})}"
        status, data = self.http.get_json(url, headers=self._s2_headers())
        if status != 200 or not isinstance(data, dict):
            return None
        return self._s2_item_to_candidate(data, requested_key=identifier)

    def batch_prefetch_s2(
        self, entries: Sequence[BibEntry], chunk_size: int = 80
    ) -> dict[str, list[Candidate]]:
        """Batch-fetch Semantic Scholar metadata by DOI, arXiv ID, ACL ID, and PMID (1 req/chunk!)."""
        if not self.s2_api_key:
            return {}
        id_to_entry_keys: dict[str, list[str]] = {}
        for e in entries:
            ids_for_entry: list[str] = []
            if e.doi:
                ids_for_entry.append(f"DOI:{normalize_doi(e.doi)}")
            if e.arxiv_id:
                ids_for_entry.append(f"ARXIV:{e.arxiv_id.lower()}")
            if e.acl_id:
                ids_for_entry.append(f"ACL:{e.acl_id}")
            if e.pmid:
                ids_for_entry.append(f"PMID:{e.pmid}")
            for s2id in dict.fromkeys(ids_for_entry):
                id_to_entry_keys.setdefault(s2id, []).append(e.key)

        all_ids = sorted(id_to_entry_keys.keys())
        out: dict[str, list[Candidate]] = {}
        if not all_ids:
            return out
        url = f"https://api.semanticscholar.org/graph/v1/paper/batch?{urlencode({'fields': self._S2_FIELDS})}"
        for i in range(0, len(all_ids), chunk_size):
            batch = all_ids[i : i + chunk_size]
            try:
                status, data = self.http.post_json(
                    url,
                    {"ids": batch},
                    headers=self._s2_headers(),
                    timeout=30.0,
                )
                if status != 200 or not isinstance(data, list):
                    continue
                for s2id, item in zip(batch, data, strict=False):
                    if not isinstance(item, dict):
                        continue
                    cand = self._s2_item_to_candidate(item, requested_key=s2id)
                    if not cand:
                        continue
                    for ekey in id_to_entry_keys.get(s2id, []):
                        out.setdefault(ekey, []).append(cand)
            except Exception:
                continue
        return out

    def search_s2(self, title: str, *, limit: int = 5) -> list[Candidate]:
        clean_title = decode_latex(title)
        if not self.s2_api_key or not clean_title:
            return []
        url = f"https://api.semanticscholar.org/graph/v1/paper/search?{urlencode({'query': clean_title, 'limit': limit, 'fields': self._S2_FIELDS})}"
        status, data = self.http.get_json(url, headers=self._s2_headers())
        if status != 200 or not isinstance(data, dict):
            return []
        cands = []
        for item in data.get("data") or []:
            c = self._s2_item_to_candidate(item)
            if c:
                cands.append(c)
        return _sort_candidates_by_title(clean_title, cands)

    # ------------------------------------------------------------------ #
    # 8. Direct URL metadata verification (NeurIPS/ICLR/PMLR/CVF/Preprints/Web)
    # ------------------------------------------------------------------ #
    def fetch_direct_url_candidate(self, url: str) -> tuple[int, Candidate | None]:
        if not url:
            return 0, None
        # GitHub repo check
        gh = re.match(
            r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+)", url, re.I
        )
        if gh:
            owner, repo = gh.group(1), gh.group(2).removesuffix(".git")
            if owner.lower() not in {"features", "orgs", "topics", "search", "users"}:
                status, data = self.http.get_json(
                    f"https://api.github.com/repos/{quote(owner)}/{quote(repo)}",
                    headers={"Authorization": f"Bearer {self.github_token}"}
                    if self.github_token
                    else None,
                )
                if status == 200 and isinstance(data, dict):
                    return 200, Candidate(
                        source="github",
                        title=str(data.get("name") or repo),
                        authors=[str((data.get("owner") or {}).get("login") or owner)],
                        year=extract_year(data.get("created_at")),
                        venue="GitHub",
                        url=str(data.get("html_url") or url),
                        identifier=str(data.get("full_name") or f"{owner}/{repo}"),
                        raw={"http_status": 200},
                    )
                return status, None

        # CVF direct PDF URL -> also check corresponding HTML abstract page!
        check_url = url
        is_pdf_url = url.lower().split("?", 1)[0].endswith(".pdf")
        if is_pdf_url and "openaccess.thecvf.com/content/" in url.lower():
            html_url = re.sub(r"/papers/([^/]+)\.pdf$", r"/html/\1.html", url)
            check_url = html_url
            is_pdf_url = False

        if is_pdf_url:
            # Just check HTTP reachability via HEAD (or lightweight GET fallback)
            try:
                resp = self.http.request(
                    url,
                    method="HEAD",
                    accept="*/*",
                    retries=1,
                    allow_statuses=(200, 301, 302, 403, 404, 405, 410),
                )
                if resp.status == 405:
                    resp = self.http.request(
                        url,
                        method="GET",
                        accept="*/*",
                        headers={"Range": "bytes=0-1023"},
                        retries=1,
                        allow_statuses=(200, 206, 403, 404, 410),
                    )
                return resp.status, None
            except Exception:
                return 0, None

        resp = self.http.get(
            check_url,
            accept="text/html,application/xhtml+xml,*/*;q=0.8",
            allow_statuses=(200, 403, 404, 410),
        )
        if resp.status != 200:
            return resp.status, None
        text = resp.text()
        if text.lstrip().startswith("%PDF-"):
            return 200, None
        meta = _html_meta(text)
        title = (
            (
                meta.get("citation_title")
                or meta.get("dc.title")
                or meta.get("og:title")
                or meta.get("twitter:title")
                or [""]
            )[0]
        ).strip()
        if not title:
            tm = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
            title = _strip_html(tm.group(1)) if tm else ""
        if not title:
            return 200, None
        authors = meta.get("citation_author") or meta.get("dc.creator") or []
        date = (
            meta.get("citation_publication_date")
            or meta.get("citation_date")
            or meta.get("dc.date")
            or [""]
        )[0]
        venue = (
            meta.get("citation_conference_title")
            or meta.get("citation_journal_title")
            or meta.get("citation_inbook_title")
            or [""]
        )[0]
        doi_raw = (meta.get("citation_doi") or meta.get("dc.identifier") or [""])[0]
        doi = extract_doi(doi_raw)
        pages_fp = (meta.get("citation_firstpage") or [""])[0]
        pages_lp = (meta.get("citation_lastpage") or [""])[0]
        pages = (
            f"{pages_fp}--{pages_lp}"
            if (pages_fp and pages_lp and pages_fp != pages_lp)
            else pages_fp
        )
        vol = (meta.get("citation_volume") or [""])[0]
        iss = (meta.get("citation_issue") or [""])[0]
        is_auth_host = any(
            h in check_url.lower()
            for h in (
                "proceedings.neurips.cc",
                "papers.nips.cc",
                "proceedings.mlr.press",
                "proceedings.iclr.cc",
                "openaccess.thecvf.com",
                "jmlr.org",
                "ecva.net",
            )
        )
        return 200, Candidate(
            source="url_meta",
            title=title,
            authors=authors,
            year=extract_year(date),
            venue=venue,
            pages=pages,
            volume=vol,
            number=iss,
            doi=doi if not doi.startswith("10.48550/arxiv") else "",
            url=url,
            identifier=doi or url,
            is_preprint=is_preprint_venue(venue)
            or "preprints.org" in url.lower()
            or "arxiv.org" in url.lower(),
            is_authoritative=is_auth_host and bool(meta.get("citation_title")),
            raw={"http_status": 200},
        )

    # ------------------------------------------------------------------ #
    # 9. ACL Anthology venue volume index (catches 2025/2026 upgrades!)
    # ------------------------------------------------------------------ #
    def fetch_acl_volume_index(self, volume_id: str) -> list[Candidate]:
        if volume_id in self._acl_vol_cache:
            return self._acl_vol_cache[volume_id]
        url = f"https://aclanthology.org/volumes/{quote(volume_id, safe='.-_')}.bib"
        resp = self.http.get(url, accept="text/plain, text/x-bibtex", timeout=40.0)
        if resp.status != 200:
            self._acl_vol_cache[volume_id] = []
            return []
        from .matching import split_authors
        from .parser import (
            _iter_bib_blocks,
            _parse_value,
            _split_assignment,
            _split_entry_content,
            _split_top_level,
            _strip_percent_comments,
        )

        cands: list[Candidate] = []
        for etype, content, _pos, _raw in _iter_bib_blocks(_strip_percent_comments(resp.text())):
            if etype not in {"inproceedings", "article"}:
                continue
            key, ftxt = _split_entry_content(content)
            fields: dict[str, str] = {}
            for assign in _split_top_level(ftxt, ","):
                name, expr = _split_assignment(assign)
                if name:
                    fields[name.lower()] = _parse_value(expr, lambda _: None)
            if not fields.get("title"):
                continue
            venue = fields.get("booktitle") or fields.get("journal") or ""
            doi = normalize_doi(fields.get("doi", "")) if fields.get("doi") else ""
            cands.append(
                Candidate(
                    source="acl_anthology",
                    title=fields["title"],
                    authors=split_authors(fields.get("author", "")),
                    year=extract_year(fields.get("year")),
                    venue=venue,
                    booktitle=fields.get("booktitle", ""),
                    journal=fields.get("journal", ""),
                    pages=fields.get("pages", ""),
                    volume=fields.get("volume", ""),
                    number=fields.get("number", ""),
                    publisher=fields.get("publisher", ""),
                    doi=doi,
                    acl_id=key,
                    url=fields.get("url") or f"https://aclanthology.org/{key}/",
                    identifier=key,
                    is_preprint=False,
                    is_authoritative=True,
                    editorial_status="accepted",
                    entry_type=etype,
                    raw={},
                )
            )
        self._acl_vol_cache[volume_id] = cands
        return cands

    def search_recent_acl_venues(self, title: str, min_year: int = 2024) -> list[Candidate]:
        """Lookup title across latest ACL Anthology volumes missing from rebiber (EMNLP 2026, TACL 2025/2026)."""
        if not hasattr(self, "_recent_acl_map"):
            self._recent_acl_map: dict[str, list[Candidate]] = {}
            volumes = [
                "2026.emnlp-main",
                "2026.findings-emnlp",
                "2026.tacl-1",
                "2025.tacl-1",
            ]
            from concurrent.futures import ThreadPoolExecutor

            def _load(vid: str) -> list[Candidate]:
                try:
                    return self.fetch_acl_volume_index(vid)
                except Exception:
                    return []

            with ThreadPoolExecutor(max_workers=4) as ex:
                for cands in ex.map(_load, volumes):
                    for c in cands:
                        k = re.sub(r"[^a-z0-9]", "", normalize_text(c.title))
                        if k:
                            self._recent_acl_map.setdefault(k, []).append(c)
        k = re.sub(r"[^a-z0-9]", "", normalize_text(title))
        hits = list(self._recent_acl_map.get(k, []))
        return [h for h in hits if (h.year or 9999) >= min_year]
