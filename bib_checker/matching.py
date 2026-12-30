"""Conservative LaTeX-aware text, title, author, year, pages, and venue matching."""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Sequence
from difflib import SequenceMatcher
from typing import Any

from .models import Candidate

_ACCENTS = {
    "'": "\u0301",
    "`": "\u0300",
    "^": "\u0302",
    '"': "\u0308",
    "~": "\u0303",
    "=": "\u0304",
    ".": "\u0307",
    "u": "\u0306",
    "v": "\u030c",
    "H": "\u030b",
    "c": "\u0327",
    "k": "\u0328",
    "b": "\u0331",
    "d": "\u0323",
    "r": "\u030a",
}
_ACCENT_RE = re.compile(
    r"\{?\\(?P<accent>['`^\"~=\.uvHckbdr])(?:\{(?P<braced>\\[ij]|[A-Za-z])\}|\s*(?P<plain>\\[ij]|[A-Za-z]))\}?"
)
_SPECIAL_TEX = {
    r"\ss": "ss",
    r"\o": "o",
    r"\O": "O",
    r"\l": "l",
    r"\L": "L",
    r"\ae": "ae",
    r"\AE": "AE",
    r"\oe": "oe",
    r"\OE": "OE",
    r"\aa": "a",
    r"\AA": "A",
    r"\i": "i",
    r"\j": "j",
    r"\textendash": "-",
    r"\textemdash": "-",
    r"\textquotedblleft": '"',
    r"\textquotedblright": '"',
    r"\textquoteleft": "'",
    r"\textquoteright": "'",
    r"\&": " & ",
    r"\%": "%",
    r"\$": "$",
    r"\_": "_",
    r"\#": "#",
}
_NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}
_TRUNCATION_MARKERS = {"others", "etal", "andothers", "etalii", "etalios"}
_TRUNCATION_RE = re.compile(r"\bet\s*\.?\s*al\.?\b", re.IGNORECASE)
_ORG_MARKERS = (
    "team",
    "group",
    "collective",
    "consortium",
    "collaboration",
    "openai",
    "anthropic",
    "google",
    "meta",
    "microsoft",
    "deepseek",
    "qwen",
    "alibaba",
    "bytedance",
    "nvidia",
    "mistral",
    "cohere",
    "huggingface",
    "hugging face",
    "research",
    "institute",
    "laboratory",
    "labs",
    "project",
    "community",
    "authors",
    "committee",
    "working group",
    "task force",
    "study group",
    "network",
    "initiative",
    "alliance",
    "foundation",
    "university",
    "center",
    "centre",
    "clinic",
    "hospital",
)
_PARTICLES = {
    "van",
    "von",
    "de",
    "del",
    "della",
    "der",
    "den",
    "di",
    "da",
    "dos",
    "das",
    "du",
    "la",
    "le",
    "al",
    "el",
    "bin",
    "ibn",
    "ter",
    "ten",
}

# Order matters: more specific tracks (Findings, Workshops) MUST appear before main conferences!
_VENUE_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    # ACL family Findings (distinct from main!)
    (
        "findings_acl",
        (
            r"\bfindings\b.*\bacl\b",
            r"\bfindings\b.*\bassociation for computational linguistics\b(?!.*\b(?:emnlp|naacl|eacl|aacl|ijcnlp|empirical methods|north american|european chapter)\b)",
            r"findings-acl",
        ),
    ),
    (
        "findings_emnlp",
        (
            r"\bfindings\b.*\bemnlp\b",
            r"\bfindings\b.*\bempirical methods in natural language processing\b",
            r"findings-emnlp",
        ),
    ),
    (
        "findings_naacl",
        (
            r"\bfindings\b.*\bnaacl\b",
            r"\bfindings\b.*\bnorth american chapter\b",
            r"findings-naacl",
        ),
    ),
    (
        "findings_eacl",
        (r"\bfindings\b.*\beacl\b", r"\bfindings\b.*\beuropean chapter\b", r"findings-eacl"),
    ),
    (
        "findings_aacl",
        (
            r"\bfindings\b.*\baacl\b",
            r"\bfindings\b.*\bijcnlp\b",
            r"findings-ijcnlp",
            r"findings-aacl",
        ),
    ),
    # ACL family workshops / specific
    ("bionlp", (r"\bbionlp\b", r"biomedical natural language processing")),
    ("semeval", (r"\bsemeval\b",)),
    ("wmt", (r"\bwmt\b", r"conference on machine translation")),
    ("conll", (r"\bconll\b", r"computational natural language learning")),
    ("tacl", (r"\btacl\b", r"transactions of the association for computational linguistics")),
    (
        "cl_journal",
        (
            r"\bcomputational linguistics\b(?!.*(?:association|meeting|annual|conference|empirical|findings|european|north american))",
        ),
    ),
    ("lrec_coling", (r"\blrec[- ]coling\b", r"language resources and evaluation")),
    ("coling", (r"\bcoling\b", r"international conference on computational linguistics")),
    (
        "naacl",
        (r"\bnaacl\b", r"north american chapter of the association for computational linguistics"),
    ),
    ("eacl", (r"\beacl\b", r"european chapter of the association for computational linguistics")),
    ("aacl", (r"\baacl\b", r"\bijcnlp\b", r"asian chapter of the association")),
    ("emnlp", (r"\bemnlp\b", r"conference on empirical methods in natural language processing")),
    ("acl", (r"\bacl\b", r"annual meeting of the association for computational linguistics")),
    # ML/AI conferences
    (
        "neurips_db",
        (
            r"(?:neurips|nips|neural information processing systems).*(?:datasets and benchmarks|dataset and benchmark)",
            r"datasets_and_benchmarks",
        ),
    ),
    ("neurips", (r"\bneurips\b", r"\bnips\b", r"neural information processing systems")),
    ("icml", (r"\bicml\b", r"international conference on machine learning")),
    ("iclr", (r"\biclr\b", r"international conference on learning representations")),
    ("colm", (r"\bcolm\b", r"conference on language modeling")),
    ("tmlr", (r"\btmlr\b", r"transactions on machine learning research")),
    ("jmlr", (r"\bjmlr\b", r"journal of machine learning research")),
    ("aistats", (r"\baistats\b", r"artificial intelligence and statistics")),
    ("uai", (r"\buai\b", r"uncertainty in artificial intelligence")),
    ("aaai", (r"\baaai\b", r"aaai conference on artificial intelligence")),
    ("ijcai", (r"\bijcai\b", r"international joint conference on artificial intelligence")),
    # Vision
    ("cvpr", (r"\bcvpr\b", r"computer vision and pattern recognition")),
    ("iccv", (r"\biccv\b", r"international conference on computer vision")),
    ("eccv", (r"\beccv\b", r"european conference on computer vision")),
    ("wacv", (r"\bwacv\b", r"winter conference on applications of computer vision")),
    # IR / Data / Web / HCI / Security
    ("sigir", (r"\bsigir\b", r"research and development in information retrieval")),
    ("kdd", (r"\bkdd\b", r"knowledge discovery and data mining")),
    ("www", (r"\bthe web conference\b", r"\bwww\b", r"world wide web")),
    ("wsdm", (r"\bwsdm\b", r"web search and data mining")),
    ("cikm", (r"\bcikm\b", r"information and knowledge management")),
    ("chi", (r"\bchi\b", r"human factors in computing systems")),
    # Medical / Science journals
    ("nejm_ai", (r"\bnejm ai\b",)),
    ("nejm", (r"\bnejm\b", r"new england journal of medicine")),
    ("lancet_dh", (r"\blancet digital health\b",)),
    ("lancet", (r"\bthe lancet\b", r"\blancet\b")),
    ("jama", (r"\bjama\b", r"journal of the american medical association")),
    ("bmj", (r"\bbmj\b", r"british medical journal")),
    ("nature_medicine", (r"\bnature medicine\b", r"\bnat\.?\s*med\b")),
    ("nature_mi", (r"\bnature machine intelligence\b", r"\bnat\.?\s*mach\.?\s*intell\b")),
    ("nature_comm", (r"\bnature communications\b", r"\bnat\.?\s*commun\b")),
    ("nature_biomed", (r"\bnature biomedical engineering\b", r"\bnat\.?\s*biomed\.?\s*eng\b")),
    ("nature_digital", (r"\bnpj digital medicine\b", r"\bnpj digit\.?\s*med\b")),
    (
        "nature",
        (
            r"^nature$",
            r"\bnature\b(?!.*(?:medicine|machine|communications|biomedical|methods|genetics|neuroscience|biotechnology|computational|scientific))",
        ),
    ),
    ("science_adv", (r"\bscience advances\b",)),
    ("science", (r"^science$",)),
    ("jbi", (r"\bjournal of biomedical informatics\b",)),
    ("jamia", (r"\bjamia\b", r"journal of the american medical informatics association")),
    ("jmir", (r"\bjmir\b", r"journal of medical internet research")),
    ("plos_med", (r"\bplos medicine\b",)),
    ("cell", (r"^cell$",)),
    ("the_innovation", (r"\bthe innovation\b",)),
    ("ai_review", (r"\bartificial intelligence review\b",)),
    ("tpami", (r"\btpami\b", r"pattern analysis and machine intelligence")),
    ("tmi", (r"\btransactions on medical imaging\b",)),
    ("miccai", (r"\bmiccai\b", r"medical image computing")),
    ("ml4h", (r"\bml4h\b", r"machine learning for health")),
    ("mlhc", (r"\bmlhc\b", r"machine learning for healthcare")),
    ("chil", (r"\bchil\b", r"conference on health, inference, and learning")),
    # Preprint servers
    ("medrxiv", (r"\bmedrxiv\b",)),
    ("biorxiv", (r"\bbiorxiv\b",)),
    ("preprints_org", (r"\bpreprints\.org\b",)),
    ("ssrn", (r"\bssrn\b",)),
    ("openreview", (r"\bopenreview\b",)),
    ("arxiv", (r"\barxiv\b", r"\bcorr\b", r"computing research repository")),
)

PREPRINT_VENUES = {"arxiv", "medrxiv", "biorxiv", "preprints_org", "ssrn", "openreview"}


def decode_latex(value: str) -> str:
    s = html.unescape(str(value or ""))

    # Handle {\'i} etc.
    def _accent_sub(m: re.Match[str]) -> str:
        letter = m.group("braced") or m.group("plain") or ""
        if letter in (r"\i", r"\j"):
            letter = letter[1]
        return unicodedata.normalize("NFC", letter + _ACCENTS[m.group("accent")])

    s = _ACCENT_RE.sub(_accent_sub, s)
    # Sort longest key first
    for cmd, repl in sorted(_SPECIAL_TEX.items(), key=lambda kv: -len(kv[0])):
        s = s.replace(cmd, repl)
    # Remove non-semantic latex formatting commands like \emph{...}, \textbf{...}, \text{...}
    s = re.sub(
        r"\\(?:emph|textit|textbf|textsc|texttt|text|textrm|mathrm|mathbf|mathit|underline|url)\s*\{([^{}]*)\}",
        r"\1",
        s,
    )
    # Drop remaining inline math delimiters and stray formatting commands
    s = s.replace("$", "")
    s = re.sub(r"\\[A-Za-z]+\s*", " ", s)
    s = s.replace("{", "").replace("}", "")
    s = (
        s.replace("ı", "i")
        .replace("ł", "l")
        .replace("Ł", "L")
        .replace("ø", "o")
        .replace("Ø", "O")
        .replace("đ", "d")
        .replace("Đ", "D")
    )
    s = (
        s.replace("ß", "ss")
        .replace("æ", "ae")
        .replace("Æ", "AE")
        .replace("œ", "oe")
        .replace("Œ", "OE")
    )
    return re.sub(r"\s+", " ", s).strip()


def normalize_text(value: str) -> str:
    s = decode_latex(value).replace("&", " and ")
    s = unicodedata.normalize("NFKD", s).casefold()
    s = "".join(c for c in s if not unicodedata.combining(c))
    # Collapse dashed/apostrophe variants gently
    s = s.replace("'", "").replace("’", "").replace("`", "")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def normalize_pages(value: str) -> str:
    s = decode_latex(value).strip()
    s = re.sub(r"[–—−\-]+", "-", s)
    s = re.sub(r"\s+", "", s)
    # Handle "e101253" or "123-45" -> "123-145"
    m = re.fullmatch(r"(\d+)-(\d+)", s)
    if m and len(m.group(2)) < len(m.group(1)):
        prefix = m.group(1)[: len(m.group(1)) - len(m.group(2))]
        s = f"{m.group(1)}-{prefix}{m.group(2)}"
    return s.lower()


def pages_equal(a: str, b: str) -> bool:
    pa, pb = normalize_pages(a), normalize_pages(b)
    if not pa or not pb:
        return False
    if pa == pb:
        return True
    # Electronic article IDs sometimes omit leading 'e'
    return pa.lstrip("e") == pb.lstrip("e") and pa.lstrip("e").isdigit()


def extract_year(value: Any) -> int | None:
    m = re.search(r"\b(18|19|20|21)\d{2}\b", str(value or ""))
    return int(m.group(0)) if m else None


def title_similarity(left: str, right: str) -> float:
    nl, nr = normalize_text(left), normalize_text(right)
    if not nl or not nr:
        return 0.0
    if nl == nr:
        return 1.0
    tl, tr = set(nl.split()), set(nr.split())
    overlap = len(tl & tr)
    union = len(tl | tr)
    jaccard = overlap / union if union else 0.0
    containment = overlap / min(len(tl), len(tr)) if min(len(tl), len(tr)) else 0.0
    seq = SequenceMatcher(None, nl, nr).ratio()
    return max(seq, 0.55 * jaccard + 0.45 * containment)


def title_exact_or_cosmetic(left: str, right: str) -> bool:
    """True only when titles differ purely in punctuation, casing, accents, LaTeX braces, or whitespace."""
    return normalize_text(left) == normalize_text(right)


def canonical_venue(value: str) -> str:
    raw = decode_latex(value).casefold()
    raw = re.sub(r"[^a-z0-9._\-\s&]", " ", raw)
    raw = re.sub(r"\s+", " ", raw).strip()
    if not raw:
        return ""
    for canon, patterns in _VENUE_PATTERNS:
        if any(re.search(pat, raw, re.IGNORECASE) for pat in patterns):
            # Distinguish workshops from main conference!
            if (
                "workshop" in raw
                and canon not in {"bionlp", "semeval", "wmt"}
                and not canon.startswith("findings_")
            ):
                return f"{canon}_workshop"
            return canon
    return ""


def is_preprint_venue(value: str) -> bool:
    v = canonical_venue(value)
    if v in PREPRINT_VENUES:
        return True
    raw = decode_latex(value).casefold()
    return any(
        m in raw
        for m in ("arxiv", "preprint", "corr", "medrxiv", "biorxiv", "preprints.org", "ssrn")
    )


def is_preprint_candidate(cand: Candidate) -> bool:
    if cand.is_preprint:
        return True
    if cand.doi and cand.doi.lower().startswith("10.48550/arxiv"):
        return True
    if cand.doi and "preprints" in cand.doi.lower():
        return True
    if cand.source in {"arxiv", "datacite"} and (not cand.venue or is_preprint_venue(cand.venue)):
        return True
    if cand.editorial_status in {"rejected", "withdrawn", "desk_rejected", "submitted"}:
        return True
    venue = cand.venue or cand.booktitle or cand.journal
    if venue and is_preprint_venue(venue):
        return True
    return bool(
        cand.url
        and "arxiv.org/" in cand.url.lower()
        and not (cand.acl_id or (cand.doi and not cand.doi.startswith("10.48550/")))
    )


def venues_compatible(left: str, right: str) -> tuple[bool, str]:
    """Compare two venue strings strictly.

    Returns (compatible, reason).
    Distinguishes Findings vs Main, Workshop vs Main, D&B vs Main, Preprint vs Published.
    """
    nl, nr = normalize_text(left), normalize_text(right)
    if not nl or not nr:
        return True, "missing"
    if nl == nr:
        return True, "exact"

    cl, cr = canonical_venue(left), canonical_venue(right)
    if cl and cr:
        if cl == cr:
            return True, "canonical_match"
        # NeurIPS Datasets and Benchmarks is commonly cited as NeurIPS
        if {cl, cr} == {"neurips", "neurips_db"}:
            return True, "track_note_neurips_db"
        # ACL vs Findings of ACL is a REAL track mismatch!
        if cl.replace("findings_", "") == cr.replace("findings_", "") and cl != cr:
            return False, f"track_mismatch ({cl} vs {cr})"
        # Workshop vs main is a REAL mismatch!
        if cl.replace("_workshop", "") == cr.replace("_workshop", "") and cl != cr:
            return False, f"workshop_vs_main ({cl} vs {cr})"
        return False, f"different_venue ({cl} vs {cr})"

    # Crossref sometimes returns full proceedings title containing acronyms/substrings
    if (len(nl) >= 8 and nl in nr) or (len(nr) >= 8 and nr in nl):
        # Guard against Findings/Workshop false containment!
        l_find = "findings" in nl
        r_find = "findings" in nr
        l_ws = "workshop" in nl
        r_ws = "workshop" in nr
        if l_find != r_find or l_ws != r_ws:
            return False, "track_or_workshop_mismatch"
        return True, "substring_match"

    # Guard against partial canonical match
    if cl and not cr:
        if "workshop" in nr and not cl.endswith("_workshop"):
            return False, "workshop_vs_main"
        if "findings" in nr and not cl.startswith("findings_"):
            return False, "findings_vs_main"
    if cr and not cl:
        if "workshop" in nl and not cr.endswith("_workshop"):
            return False, "workshop_vs_main"
        if "findings" in nl and not cr.startswith("findings_"):
            return False, "findings_vs_main"

    return False, f"unmatched_venue ({left!r} vs {right!r})"


def split_authors(author_field: str | Sequence[str]) -> list[str]:
    if not author_field:
        return []
    if isinstance(author_field, (list, tuple)):
        return [str(a).strip() for a in author_field if str(a).strip()]
    # Protect "and" inside nested braces (e.g. {Research and Development Team})
    parts: list[str] = []
    text = str(author_field).strip()
    depth = 0
    buf: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            buf.append(text[i : i + 2])
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
        if depth == 0:
            m = re.match(r"\s+and\s+", text[i:], flags=re.IGNORECASE)
            if m and buf:
                parts.append("".join(buf).strip())
                buf = []
                i += m.end()
                continue
        buf.append(ch)
        i += 1
    if buf:
        parts.append("".join(buf).strip())
    return [p for p in parts if p]


def is_truncation_marker(author: str) -> bool:
    plain = re.sub(r"[^a-z]", "", normalize_text(author))
    return plain in _TRUNCATION_MARKERS or bool(_TRUNCATION_RE.search(author))


def is_org_author(author: str) -> bool:
    low = normalize_text(author)
    if not low:
        return False
    return any(m in low for m in _ORG_MARKERS)


def _given_tokens(first: str) -> tuple[list[str], list[bool]]:
    words: list[str] = []
    is_init: list[bool] = []
    raw = decode_latex(first)
    for tok in re.split(r"\s+", raw.strip()):
        if not tok:
            continue
        plain = re.sub(r"[^a-z0-9]", "", normalize_text(tok))
        if not plain or plain in _NAME_SUFFIXES:
            continue
        pieces = [p for p in re.split(r"[.\-‐–]+", tok) if p]
        letters = re.sub(r"[^A-Za-z]", "", tok)
        if (
            re.fullmatch(r"([A-Z]\.)+[A-Z]?\.?", tok)
            or (len(letters) in (2, 3) and letters.isupper() and letters == tok)
            or (len(pieces) > 1 and all(len(p) == 1 and p.isupper() for p in pieces))
        ):
            for ch in plain:
                words.append(ch)
                is_init.append(True)
            continue
        words.append(plain)
        is_init.append(len(plain) == 1)
    return words, is_init


def parse_author_identity(author: str) -> dict[str, Any]:
    raw = decode_latex(author).strip()
    if not raw:
        return {
            "raw": author,
            "display": "",
            "last": "",
            "last_tokens": [],
            "given_words": [],
            "given_init": [],
            "all_tokens": set(),
            "is_org": False,
        }
    org = is_org_author(author)
    if "," in author and not org:
        pieces = author.split(",")
        family_raw = pieces[0]
        # Handle BibTeX "Last, Jr, First"
        given_raw = pieces[2] if len(pieces) >= 3 else pieces[1]
    elif org:
        family_raw = raw
        given_raw = ""
    else:
        toks = raw.split()
        while len(toks) > 1 and normalize_text(toks[-1]) in _NAME_SUFFIXES:
            toks.pop()
        if len(toks) == 1:
            family_raw = toks[0]
            given_raw = ""
        else:
            # Handle simple compound surname particles
            family_idx = len(toks) - 1
            while family_idx > 1 and normalize_text(toks[family_idx - 1]) in _PARTICLES:
                family_idx -= 1
            family_raw = " ".join(toks[family_idx:])
            given_raw = " ".join(toks[:family_idx])

    last_tokens = [w for w in normalize_text(family_raw).split() if w and w not in _NAME_SUFFIXES]
    g_words, g_init = _given_tokens(given_raw)
    all_tokens = set(last_tokens) | set(g_words)
    last_key = last_tokens[-1] if last_tokens else ""
    display = (
        f"{decode_latex(given_raw).strip()} {decode_latex(family_raw).strip()}".strip()
        if given_raw
        else decode_latex(family_raw).strip()
    )
    return {
        "raw": author,
        "display": display,
        "last": last_key,
        "last_tokens": last_tokens,
        "given_words": g_words,
        "given_init": g_init,
        "all_tokens": all_tokens,
        "is_org": org,
    }


def _given_compatible(
    a: dict[str, Any], b: dict[str, Any], *, loose_slot: bool = False
) -> tuple[bool, float]:
    aw, ai = a["given_words"], a["given_init"]
    bw, bi = b["given_words"], b["given_init"]
    if not aw or not bw:
        return True, 0.85
    # Compare first given name strictly!
    x, y = aw[0], bw[0]
    xi, yi = ai[0], bi[0]
    if x == y:
        # Check remaining tokens (tolerate omitted middle initial / middle name)
        score = 1.0
        if (
            len(aw) > 1
            and len(bw) > 1
            and aw[1][0] != bw[1][0]
            and not any(t[0] == aw[1][0] for t in bw[1:])
            and not any(t[0] == bw[1][0] for t in aw[1:])
        ):
            score = 0.88
        return True, score
    # Hyphenated/collapsed given name match (e.g., ["wen", "tau"] vs ["wentau"])
    ax_join = "".join(aw)
    bx_join = "".join(bw)
    if ax_join == bx_join:
        return True, 0.98
    if "".join(aw[:2]) == y or x == "".join(bw[:2]):
        return True, 0.95
    if xi or yi:
        if x[0] == y[0]:
            return True, 0.92
        return False, 0.0
    if loose_slot:
        short, long = (x, y) if len(x) <= len(y) else (y, x)
        if len(short) >= 2 and (
            long.startswith(short) or (len(short) >= 4 and _within_one_edit(x, y))
        ):
            return True, 0.80
    return False, 0.0


def _within_one_edit(x: str, y: str) -> bool:
    if abs(len(x) - len(y)) > 1:
        return False
    i = 0
    while i < len(x) and i < len(y) and x[i] == y[i]:
        i += 1
    if len(x) == len(y):
        return x[i + 1 :] == y[i + 1 :]
    if len(x) > len(y):
        return x[i + 1 :] == y[i:]
    return x[i:] == y[i + 1 :]


def author_pair_score(left: str, right: str, *, loose_slot: bool = False) -> float:
    a = parse_author_identity(left)
    b = parse_author_identity(right)
    if a["is_org"] or b["is_org"]:
        na, nb = normalize_text(left), normalize_text(right)
        if na == nb or (len(na) >= 4 and (na in nb or nb in na)):
            return 0.95
        return 0.0
    if not a["last"] or not b["last"]:
        return 0.0
    if a["last"] == b["last"]:
        ok, sc = _given_compatible(a, b, loose_slot=loose_slot)
        if ok:
            return sc
        # Handle hyphenated surname vs single surname? Check last_tokens
        return 0.0
    # Compound surname match (e.g., "Chen-Wei" vs "Wei" or "da Silva" vs "Silva")
    if "-".join(a["last_tokens"]) == b["last"] or a["last"] == "-".join(b["last_tokens"]):
        ok, sc = _given_compatible(a, b, loose_slot=loose_slot)
        return sc * 0.95 if ok else 0.0
    if "".join(a["last_tokens"]) == "".join(b["last_tokens"]):
        ok, sc = _given_compatible(a, b, loose_slot=loose_slot)
        return sc * 0.95 if ok else 0.0
    # Swapped name order ("Lim, Yao Chong" vs "Chong, Lim-Yao" or "Zhang Wei" vs "Wei Zhang")
    if b["last"] in a["all_tokens"] and a["last"] in b["all_tokens"]:
        return 0.85
    # One-edit typo in surname (only in loose_slot check!)
    if loose_slot and len(a["last"]) >= 4 and _within_one_edit(a["last"], b["last"]):
        ok, _ = _given_compatible(a, b, loose_slot=True)
        if ok:
            return 0.72
    return 0.0


def compare_authors(
    expected_raw: str | Sequence[str],
    actual_raw: str | Sequence[str],
    *,
    actual_truncated: bool = False,
    actual_total: int | None = None,
) -> dict[str, Any]:
    """Strict, hallucination-aware author comparison."""
    exp_list = split_authors(expected_raw)
    act_list = split_authors(actual_raw)

    exp_trunc = any(is_truncation_marker(a) for a in exp_list)
    act_trunc = actual_truncated or any(is_truncation_marker(a) for a in act_list)

    exp_clean = [a for a in exp_list if not is_truncation_marker(a)]
    act_clean = [a for a in act_list if not is_truncation_marker(a)]
    if actual_total is not None and actual_total > len(act_clean):
        act_trunc = True

    if not exp_clean or not act_clean:
        return {
            "status": "not_available",
            "score": None,
            "first_match": None,
            "bib_count": len(exp_clean),
            "retrieved_count": len(act_clean),
            "bib_truncated": exp_trunc,
            "retrieved_truncated": act_trunc,
            "missing_in_bib": [],
            "extra_in_bib": [],
            "reordered": [],
            "spelling_variants": [],
            "matched_pairs": [],
        }

    # Best-edge matching first
    edges = []
    for i, ea in enumerate(exp_clean):
        for j, aa in enumerate(act_clean):
            sc = author_pair_score(ea, aa, loose_slot=False)
            if sc > 0:
                edges.append((sc, i, j))
    edges.sort(key=lambda x: (-x[0], 0 if x[1] == x[2] else 1, x[1], x[2]))

    used_e: set[int] = set()
    used_a: set[int] = set()
    pairs: dict[int, tuple[int, float]] = {}
    for sc, i, j in edges:
        if i not in used_e and j not in used_a:
            used_e.add(i)
            used_a.add(j)
            pairs[i] = (j, sc)

    # Check loose_slot for minor spelling variants / nicknames in the exact same position
    spelling_variants: list[str] = []
    for i in range(len(exp_clean)):
        if i in pairs:
            continue
        prev_j = pairs[i - 1][0] if (i - 1) in pairs else -1
        cand_j = prev_j + 1 if i > 0 else 0
        if cand_j < len(act_clean) and cand_j not in used_a:
            sc = author_pair_score(exp_clean[i], act_clean[cand_j], loose_slot=True)
            if sc > 0:
                used_e.add(i)
                used_a.add(cand_j)
                pairs[i] = (cand_j, sc)
                de = parse_author_identity(exp_clean[i])["display"]
                da = parse_author_identity(act_clean[cand_j])["display"]
                spelling_variants.append(f"#{i + 1}: Bib='{de}' vs Official='{da}'")

    matched_count = len(pairs)
    first_match = 0 in pairs and pairs[0][0] == 0

    extra_in_bib = (
        []
        if act_trunc
        else [
            f"#{i + 1} {parse_author_identity(exp_clean[i])['display']}"
            for i in range(len(exp_clean))
            if i not in used_e
        ]
    )
    missing_in_bib = (
        []
        if exp_trunc
        else [
            f"#{j + 1} {parse_author_identity(act_clean[j])['display']}"
            for j in range(len(act_clean))
            if j not in used_a
        ]
    )
    # Also detect skipped authors even when bib is truncated!
    if exp_trunc and pairs:
        max_matched_a = max(j for j, _ in pairs.values())
        skipped = [
            f"#{j + 1} {parse_author_identity(act_clean[j])['display']}"
            for j in range(max_matched_a + 1)
            if j not in used_a
        ]
        if skipped:
            missing_in_bib = skipped

    ordered_pairs = sorted((i, j) for i, (j, _) in pairs.items())
    reordered: list[str] = []
    if len(ordered_pairs) >= 2:
        actual_positions = [j for _, j in ordered_pairs]
        if actual_positions != sorted(actual_positions):
            ranks = {j: r for r, j in enumerate(sorted(actual_positions))}
            for rank_e, (i, j) in enumerate(ordered_pairs):
                if ranks[j] != rank_e:
                    da = parse_author_identity(act_clean[j])["display"]
                    reordered.append(f"{da} (Bib #{i + 1} -> Official #{j + 1})")

    denom = (
        min(len(exp_clean), len(act_clean))
        if (exp_trunc or act_trunc)
        else max(len(exp_clean), len(act_clean))
    )
    score = matched_count / denom if denom else 0.0

    # Determine status
    if matched_count == 0:
        status = "major_mismatch"
    elif extra_in_bib:
        # ANY author listed in Bib that is NOT in the official record is suspicious!
        status = "major_mismatch"
    elif not first_match and not (act_trunc and 0 not in used_e):
        # First author mismatch is major!
        status = "major_mismatch"
    elif missing_in_bib:
        # Missing authors from a non-truncated bib (or skipped before `and others`)
        status = "missing_authors"
    elif reordered:
        status = "reordered"
    elif spelling_variants:
        status = "spelling_variant"
    elif exp_trunc:
        status = "truncated_match"
    else:
        status = "match"

    return {
        "status": status,
        "score": round(score, 3),
        "first_match": first_match,
        "bib_count": len(exp_clean),
        "retrieved_count": len(act_clean),
        "bib_truncated": exp_trunc,
        "retrieved_truncated": act_trunc,
        "missing_in_bib": missing_in_bib,
        "extra_in_bib": extra_in_bib,
        "reordered": reordered,
        "spelling_variants": spelling_variants,
        "matched_pairs": ordered_pairs,
    }


def is_same_paper(
    title_a: str,
    authors_a: str | Sequence[str],
    year_a: int | None,
    title_b: str,
    authors_b: str | Sequence[str],
    year_b: int | None,
    *,
    year_tolerance: int = 3,
    min_title_sim: float = 0.88,
) -> bool:
    ts = title_similarity(title_a, title_b)
    if ts < min_title_sim:
        return False
    if year_a is not None and year_b is not None and abs(year_a - year_b) > year_tolerance:
        return False
    ac = compare_authors(authors_a, authors_b)
    if ac["status"] == "not_available":
        return ts >= 0.96
    return (ac["score"] or 0.0) >= 0.45 and bool(ac["first_match"] or (ac["score"] or 0.0) >= 0.65)
