"""Robust BibTeX parser and recursive LaTeX citation scanner."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from pathlib import Path

from .models import BibEntry

_IGNORED_BIB_BLOCKS = {"comment", "preamble", "string"}

_MONTH_MACROS = {
    "jan": "January",
    "feb": "February",
    "mar": "March",
    "apr": "April",
    "may": "May",
    "jun": "June",
    "jul": "July",
    "aug": "August",
    "sep": "September",
    "oct": "October",
    "nov": "November",
    "dec": "December",
}

_DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.IGNORECASE)
_ARXIV_NEW_RE = re.compile(r"(?<![\d.])(\d{4}\.\d{4,5})(v\d+)?(?![\d.])", re.IGNORECASE)
_ARXIV_OLD_RE = re.compile(r"\b([a-z-]+(?:\.[A-Z]{2})?/\d{7})(v\d+)?\b")
_ACL_URL_RE = re.compile(
    r"aclanthology\.org/(?:volumes/)?([A-Za-z0-9][A-Za-z0-9.\-_]*?)(?:\.pdf|\.bib|/)?(?:[?#]|$)",
    re.IGNORECASE,
)
_ACL_DOI_RE = re.compile(r"10\.18653/(?:v1/)?([A-Za-z0-9][A-Za-z0-9.\-_]+)", re.IGNORECASE)
_OPENREVIEW_RE = re.compile(r"openreview\.net/(?:forum|pdf)\?id=([A-Za-z0-9_\-]+)", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s{}<>\"']+", re.IGNORECASE)
_PMID_RE = re.compile(r"pubmed\.ncbi\.nlm\.nih\.gov/(\d{5,10})", re.IGNORECASE)

_COMMAND_RE = re.compile(r"\\([A-Za-z@]+)")
_VERBATIM_ENV_RE = re.compile(
    r"\\begin\s*\{(?P<env>verbatim\*?|Verbatim|lstlisting|minted|comment)\}"
    r".*?\\end\s*\{(?P=env)\}",
    re.DOTALL,
)
_CITATION_COMMANDS = {
    "autocite",
    "autocites",
    "cite",
    "citealp",
    "citealt",
    "citeauthor",
    "citedate",
    "citefield",
    "citefullauthor",
    "citelabel",
    "citep",
    "cites",
    "citet",
    "citetext",
    "citetitle",
    "citeurl",
    "citeyear",
    "citeyearpar",
    "footcite",
    "footcites",
    "footfullcite",
    "fullcite",
    "headlesscite",
    "nocite",
    "notecite",
    "onlinecite",
    "parencite",
    "parencites",
    "smartcite",
    "smartcites",
    "supercite",
    "textcite",
    "textcites",
    "citetalias",
    "citepalias",
    "defcitealias",
}
_MULTI_CITATION_COMMANDS = {c for c in _CITATION_COMMANDS if c.endswith("cites")}


def normalize_doi(value: str) -> str:
    val = str(value or "").strip()
    val = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", val, flags=re.IGNORECASE)
    val = re.sub(r"^doi:\s*", "", val, flags=re.IGNORECASE)
    val = val.rstrip(".,;)}]")
    # Strip LaTeX escaping like \_
    val = val.replace(r"\_", "_")
    return val.lower()


def extract_doi(text: str) -> str:
    m = _DOI_RE.search(str(text or "").replace(r"\_", "_"))
    return normalize_doi(m.group(0)) if m else ""


def extract_arxiv_from_text(text: str, *, needs_marker: bool = True) -> tuple[str, str]:
    t = str(text or "")
    if not t:
        return "", ""
    if needs_marker and not re.search(r"arxiv|corr", t, re.IGNORECASE):
        return "", ""
    m = _ARXIV_NEW_RE.search(t)
    if m:
        return m.group(1), (m.group(2) or "").lower()
    if re.search(r"arxiv", t, re.IGNORECASE):
        m_old = _ARXIV_OLD_RE.search(t)
        if m_old:
            return m_old.group(1), (m_old.group(2) or "").lower()
    return "", ""


def populate_identifiers(entry: BibEntry) -> None:
    """Extract normalized DOI, arXiv ID, ACL Anthology ID, OpenReview ID, PMID, URL."""
    raw_doi = entry.get("doi")
    url_val = ""
    for f in ("url", "howpublished", "note"):
        m = _URL_RE.search(entry.get(f))
        if m:
            url_val = m.group(0).rstrip(".,;:)]}")
            break
    entry.url = url_val

    doi = normalize_doi(raw_doi) if raw_doi else ""
    if not doi and url_val:
        m = re.search(r"doi\.org/(10\.\d{4,9}/[^\s?#]+)", url_val, re.IGNORECASE)
        if m:
            doi = normalize_doi(m.group(1))
    # Only keep syntactically valid DOI (still preserve bad raw doi in fields for lint!)
    arxiv_id, arxiv_ver = "", ""
    if doi.startswith("10.48550/arxiv."):
        rest = doi[len("10.48550/arxiv.") :]
        arxiv_id, arxiv_ver = extract_arxiv_from_text(f"arXiv:{rest}", needs_marker=False)
        doi = ""  # An arXiv DOI is an arXiv identifier, not a peer-reviewed venue DOI.
    elif doi and not re.match(r"^10\.\d{4,9}/\S+$", doi):
        doi = ""
    entry.doi = doi

    if not arxiv_id:
        eprint = entry.get("eprint")
        prefix = f"{entry.get('archiveprefix')} {entry.get('eprinttype')}"
        if eprint and (re.search(r"arxiv", prefix, re.IGNORECASE) or not prefix.strip()):
            arxiv_id, arxiv_ver = extract_arxiv_from_text(f"arXiv:{eprint}", needs_marker=False)
    for f in ("journal", "url", "note", "howpublished", "booktitle", "arxiv", "arxiv_id"):
        if not arxiv_id:
            arxiv_id, arxiv_ver = extract_arxiv_from_text(
                entry.get(f), needs_marker=(f not in {"arxiv", "arxiv_id"})
            )
        elif not arxiv_ver:
            cand_id, cand_ver = extract_arxiv_from_text(
                entry.get(f), needs_marker=(f not in {"arxiv", "arxiv_id"})
            )
            if cand_id.lower() == arxiv_id.lower() and cand_ver:
                arxiv_ver = cand_ver
    entry.arxiv_id = arxiv_id.lower()
    entry.arxiv_version = arxiv_ver

    # ACL Anthology ID
    acl_id = ""
    for candidate_url in (entry.get("url"), entry.get("note"), entry.get("howpublished")):
        if not candidate_url:
            continue
        m = _ACL_URL_RE.search(candidate_url)
        if m:
            aid = m.group(1).strip("/")
            # Exclude top-level venue/event pages
            if aid.lower() not in {"venues", "events", "people", "faq", "info", "volumes"}:
                acl_id = aid
                break
    if not acl_id and doi:
        m = _ACL_DOI_RE.search(doi)
        if m:
            acl_id = m.group(1)
    entry.acl_id = acl_id

    # OpenReview ID
    for f in ("url", "note", "howpublished"):
        m = _OPENREVIEW_RE.search(entry.get(f))
        if m:
            entry.openreview_id = m.group(1)
            break

    # PMID
    pmid = entry.get("pmid")
    if pmid and re.fullmatch(r"\d{5,10}", pmid.strip()):
        entry.pmid = pmid.strip()
    elif url_val:
        m = _PMID_RE.search(url_val)
        if m:
            entry.pmid = m.group(1)


def parse_bib_file(path: str | Path) -> tuple[list[BibEntry], list[dict]]:
    """Parse a BibTeX file preserving ALL entries (including duplicate keys!).

    Returns (entries_list, parse_warnings).
    """
    p = Path(path)
    text = p.read_text(encoding="utf-8-sig", errors="replace")
    stripped = _strip_percent_comments(text)
    blocks = list(_iter_bib_blocks(stripped))

    raw_macros: dict[str, str] = {}
    for entry_type, content, _pos, _raw in blocks:
        if entry_type == "string":
            for assignment in _split_top_level(content, ","):
                name, expr = _split_assignment(assignment)
                if name is not None:
                    raw_macros[name.lower()] = expr

    resolved_macros: dict[str, str] = dict(_MONTH_MACROS)

    def resolve_macro(name: str, resolving: set[str] | None = None) -> str | None:
        norm = name.lower()
        if norm in resolved_macros:
            return resolved_macros[norm]
        if norm not in raw_macros:
            return None
        resolving = set() if resolving is None else resolving
        if norm in resolving:
            return name
        resolving.add(norm)
        val = _parse_value(raw_macros[norm], lambda item: resolve_macro(item, resolving))
        resolving.remove(norm)
        resolved_macros[norm] = val
        return val

    entries: list[BibEntry] = []
    warnings: list[dict] = []
    for entry_type, content, start_pos, raw_text in blocks:
        if entry_type in _IGNORED_BIB_BLOCKS:
            continue
        line_no = text.count("\n", 0, start_pos) + 1
        key, field_text = _split_entry_content(content)
        fields: dict[str, str] = {}
        unparsed_parts: list[str] = []
        for assignment in _split_top_level(field_text, ","):
            if not assignment.strip():
                continue
            name, expr = _split_assignment(assignment)
            if name is not None:
                lname = name.lower()
                if lname in fields:
                    warnings.append(
                        {
                            "file": str(p),
                            "line": line_no,
                            "key": key,
                            "code": "duplicate_field",
                            "message": f"Duplicate field '{lname}' inside entry '{key}'",
                        }
                    )
                fields[lname] = _parse_value(expr, resolve_macro)
            else:
                unparsed_parts.append(assignment.strip()[:80])

        entry = BibEntry(
            key=key,
            entry_type=entry_type,
            fields=fields,
            source_file=str(p),
            line_number=line_no,
            raw_text=raw_text,
            unparsed="; ".join(unparsed_parts),
        )
        populate_identifiers(entry)
        entries.append(entry)

    return entries, warnings


def parse_bib_files(paths: list[str | Path]) -> tuple[list[BibEntry], list[dict]]:
    all_entries: list[BibEntry] = []
    all_warnings: list[dict] = []
    for p in paths:
        ents, warns = parse_bib_file(p)
        all_entries.extend(ents)
        all_warnings.extend(warns)
    return all_entries, all_warnings


def find_citation_keys(tex_path: str | Path) -> tuple[set[str], list[str]]:
    """Recursively scan LaTeX root file (or directory) for citation keys.

    Returns (cited_keys, visited_files).
    """
    requested = Path(tex_path)
    citations: set[str] = set()
    visited: set[Path] = set()
    visited_list: list[str] = []

    def visit(path: Path) -> None:
        resolved = path.resolve()
        if resolved in visited or not path.is_file():
            return
        visited.add(resolved)
        visited_list.append(str(path))
        content = path.read_text(encoding="utf-8-sig", errors="replace")
        file_cites, includes = _scan_latex(content)
        citations.update(file_cites)
        for inc in includes:
            target = _resolve_tex_path(path.parent / inc)
            if not target.is_file() and requested.is_file():
                target = _resolve_tex_path(requested.parent / inc)
            visit(target)

    if requested.is_dir():
        for root in sorted(requested.rglob("*.tex")):
            visit(root)
    else:
        visit(_resolve_tex_path(requested))

    return citations, visited_list


def parse_paperlinks_tex(path: str | Path) -> dict[str, str]:
    """Extract custom \\csname urlKEY\\endcsname{URL} mappings from a paperlinks.tex file."""
    p = Path(path)
    if not p.is_file():
        return {}
    text = p.read_text(encoding="utf-8-sig", errors="replace")
    result: dict[str, str] = {}
    for m in re.finditer(r"\\csname\s+url([A-Za-z0-9_\-:]+)\s*\\endcsname\s*\{([^}]+)\}", text):
        result[m.group(1).strip()] = m.group(2).strip()
    return result


def parse_bib_text_single(bib_text: str) -> dict[str, str] | None:
    """Parse the first BibTeX entry from a string (e.g. ACL Anthology .bib)."""
    blocks = list(_iter_bib_blocks(_strip_percent_comments(bib_text)))
    for entry_type, content, _pos, _raw in blocks:
        if entry_type in _IGNORED_BIB_BLOCKS:
            continue
        key, field_text = _split_entry_content(content)
        fields: dict[str, str] = {"_entry_type": entry_type, "_key": key}
        for assignment in _split_top_level(field_text, ","):
            if not assignment.strip():
                continue
            name, expr = _split_assignment(assignment)
            if name is not None:
                fields[name.lower()] = _parse_value(expr, lambda m: _MONTH_MACROS.get(m.lower()))
        return fields
    return None


def _strip_percent_comments(text: str) -> str:
    # Preserve character positions for line-number calculation by replacing comments with spaces!
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "%" and not _is_escaped(text, i):
            nl = text.find("\n", i)
            if nl < 0:
                out.append(" " * (n - i))
                break
            out.append(" " * (nl - i))
            out.append("\n")
            i = nl + 1
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _iter_bib_blocks(text: str) -> Iterator[tuple[str, str, int, str]]:
    i = 0
    n = len(text)
    while i < n:
        marker = text.find("@", i)
        if marker < 0:
            return
        name_start = marker + 1
        while name_start < n and text[name_start].isspace():
            name_start += 1
        name_end = name_start
        while name_end < n and (text[name_end].isalnum() or text[name_end] in "_-"):
            name_end += 1
        entry_type = text[name_start:name_end].lower()
        opener_idx = name_end
        while opener_idx < n and text[opener_idx].isspace():
            opener_idx += 1
        if not entry_type or opener_idx >= n or text[opener_idx] not in "{(":
            i = marker + 1
            continue
        opener = text[opener_idx]
        closer = "}" if opener == "{" else ")"
        end = _find_bib_block_end(text, opener_idx, opener, closer)
        if end is None:
            return
        yield entry_type, text[opener_idx + 1 : end], marker, text[marker : end + 1]
        i = end + 1


def _find_bib_block_end(text: str, start: int, opener: str, closer: str) -> int | None:
    outer_depth = 1
    brace_depth = 0
    quoted = False
    i = start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        # Only toggle quoted at outer_depth==1 and brace_depth==0 to avoid unmatched " inside braces
        if ch == '"' and brace_depth == 0:
            if opener == "{" and outer_depth == 1:
                quoted = not quoted
                i += 1
                continue
            if opener == "(" and outer_depth == 1:
                quoted = not quoted
                i += 1
                continue
        if quoted:
            i += 1
            continue
        if opener == "{":
            if ch == "{":
                outer_depth += 1
            elif ch == "}":
                outer_depth -= 1
                if outer_depth == 0:
                    return i
        else:
            if ch == "{":
                brace_depth += 1
            elif ch == "}" and brace_depth:
                brace_depth -= 1
            elif brace_depth == 0:
                if ch == "(":
                    outer_depth += 1
                elif ch == ")":
                    outer_depth -= 1
                    if outer_depth == 0:
                        return i
        i += 1
    return None


def _split_entry_content(content: str) -> tuple[str, str]:
    parts = _split_top_level(content, ",", maxsplit=1)
    return (parts[0].strip() if parts else "", parts[1] if len(parts) == 2 else "")


def _split_assignment(assignment: str) -> tuple[str | None, str]:
    parts = _split_top_level(assignment, "=", maxsplit=1)
    if len(parts) != 2 or not parts[0].strip():
        return None, ""
    name = parts[0].strip()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_\-:]*", name):
        return None, ""
    return name, parts[1].strip()


def _split_top_level(text: str, separator: str, *, maxsplit: int = -1) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    quoted = False
    splits = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"' and depth == 0:
            quoted = not quoted
        elif not quoted:
            if ch == "{":
                depth += 1
            elif ch == "}" and depth:
                depth -= 1
            elif ch == separator and depth == 0 and (maxsplit < 0 or splits < maxsplit):
                parts.append(text[start:i])
                start = i + 1
                splits += 1
        i += 1
    parts.append(text[start:])
    return parts


def _parse_value(expression: str, resolve_macro: Callable[[str], str | None]) -> str:
    values: list[str] = []
    for part in _split_top_level(expression.strip(), "#"):
        val = part.strip()
        if not val:
            continue
        if _has_outer_delimiters(val, "{", "}") or _has_outer_delimiters(val, '"', '"'):
            values.append(val[1:-1])
        else:
            resolved = resolve_macro(val)
            values.append(resolved if resolved is not None else val)
    return re.sub(r"\s+", " ", "".join(values)).strip()


def _has_outer_delimiters(value: str, opener: str, closer: str) -> bool:
    if len(value) < 2 or value[0] != opener or value[-1] != closer:
        return False
    if opener == '"':
        return not _is_escaped(value, len(value) - 1)
    depth = 0
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\":
            i += 2
            continue
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0 and i != len(value) - 1:
                return False
        i += 1
    return depth == 0


def _scan_latex(text: str) -> tuple[set[str], list[str]]:
    text = _mask_verbatim(_strip_percent_comments(text))
    citations: set[str] = set()
    includes: list[str] = []
    for m in _COMMAND_RE.finditer(text):
        if _is_escaped(text, m.start()):
            continue
        cmd = m.group(1).lower()
        if cmd in _CITATION_COMMANDS:
            args = _citation_arguments(text, m.end(), multiple=cmd in _MULTI_CITATION_COMMANDS)
            for arg in args:
                for key in arg.split(","):
                    k = key.strip()
                    if k:
                        citations.add(k)
        elif cmd == "paper":
            # Custom macro \paper{KEY}{Label} links via paperlinks.tex rather than \bibliography.
            # Note: these link to urlKEY in paperlinks.tex, handled separately if desired.
            pass
        elif cmd in {"input", "include"}:
            arg = _include_argument(text, m.end())
            if arg:
                for item in arg.split(","):
                    if item.strip():
                        includes.append(item.strip())
    return citations, includes


def _citation_arguments(text: str, pos: int, *, multiple: bool) -> list[str]:
    pos = _skip_space(text, pos)
    if pos < len(text) and text[pos] == "*":
        pos = _skip_space(text, pos + 1)
    args: list[str] = []
    while True:
        while pos < len(text) and text[pos] == "[":
            grp = _read_group(text, pos, "[", "]")
            if grp is None:
                return args
            _, pos = grp
            pos = _skip_space(text, pos)
        if pos >= len(text) or text[pos] != "{":
            return args
        grp = _read_group(text, pos, "{", "}")
        if grp is None:
            return args
        arg, pos = grp
        args.append(arg)
        if not multiple:
            return args
        pos = _skip_space(text, pos)


def _include_argument(text: str, pos: int) -> str | None:
    pos = _skip_space(text, pos)
    if pos >= len(text):
        return None
    if text[pos] == "{":
        grp = _read_group(text, pos, "{", "}")
        return grp[0] if grp else None
    end = pos
    while end < len(text) and not text[end].isspace() and text[end] not in "{}":
        end += 1
    return text[pos:end] or None


def _read_group(text: str, pos: int, opener: str, closer: str) -> tuple[str, int] | None:
    if pos >= len(text) or text[pos] != opener:
        return None
    depth = 1
    i = pos + 1
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return text[pos + 1 : i], i + 1
        i += 1
    return None


def _skip_space(text: str, pos: int) -> int:
    while pos < len(text) and text[pos].isspace():
        pos += 1
    return pos


def _mask_verbatim(text: str) -> str:
    text = _VERBATIM_ENV_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    chars = list(text)
    for m in re.finditer(r"\\verb\*?", text):
        delim_idx = m.end()
        if delim_idx >= len(text):
            continue
        delim = text[delim_idx]
        if delim.isspace() or delim.isalnum():
            continue
        end = text.find(delim, delim_idx + 1)
        if end < 0:
            continue
        for idx in range(m.start(), end + 1):
            if chars[idx] != "\n":
                chars[idx] = " "
    return "".join(chars)


def _resolve_tex_path(path: Path) -> Path:
    if path.is_file():
        return path
    cand = Path(f"{path}.tex")
    return cand if cand.is_file() else path


def _is_escaped(text: str, pos: int) -> bool:
    bs = 0
    pos -= 1
    while pos >= 0 and text[pos] == "\\":
        bs += 1
        pos -= 1
    return bs % 2 == 1
