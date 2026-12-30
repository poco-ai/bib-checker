"""rebiber-style title acronym protection and suggested corrected BibTeX generation."""

from __future__ import annotations

import re

from .models import BibEntry, Candidate

# High-confidence AI/NLP/Medical acronyms that BibTeX title-casing styles would break.
PROTECT_ACRONYMS = (
    "LLMs",
    "LLM",
    "VLMs",
    "VLM",
    "MLLMs",
    "MLLM",
    "LVLM",
    "LVLMs",
    "NLP",
    "RLHF",
    "RLAIF",
    "RLVR",
    "DPO",
    "PPO",
    "GRPO",
    "KTO",
    "IPO",
    "SFT",
    "RL",
    "CoT",
    "ToT",
    "GoT",
    "RAG",
    "GraphRAG",
    "PRMs",
    "PRM",
    "ORMs",
    "ORM",
    "GRMs",
    "GRM",
    "RMs",
    "RM",
    "QA",
    "VQA",
    "IR",
    "AI",
    "ML",
    "DL",
    "MRI",
    "CT",
    "ECG",
    "EEG",
    "EHR",
    "ICU",
    "DNA",
    "RNA",
    "USMLE",
    "MIMIC",
    "HIPAA",
    "FDA",
    "PubMed",
    "MedQA",
    "MedMCQA",
    "GPT",
    "BERT",
    "RoBERTa",
    "T5",
    "LoRA",
    "QLoRA",
    "API",
    "SQL",
    "JSON",
    "PDF",
    "OCR",
    "CLIP",
    "ViT",
    "ACL",
    "EMNLP",
    "NAACL",
    "EACL",
    "ICLR",
    "ICML",
    "NeurIPS",
    "CVPR",
    "ICCV",
    "ECCV",
    "AAAI",
    "IJCAI",
    "TMLR",
    "JMLR",
    "TACL",
    "HITL",
)


def protect_title_acronyms(title: str) -> str:
    """Wrap unbraced known acronyms inside a BibTeX title in `{...}`."""
    if not title or (title.startswith("{") and title.endswith("}")):
        return title
    result: list[str] = []
    depth = 0
    i = 0
    n = len(title)
    while i < n:
        ch = title[i]
        if ch == "\\":
            result.append(title[i : i + 2])
            i += 2
            continue
        if ch == "{":
            depth += 1
            result.append(ch)
            i += 1
            continue
        if ch == "}" and depth:
            depth -= 1
            result.append(ch)
            i += 1
            continue
        if depth == 0 and ch.isalnum():
            j = i
            while j < n and (title[j].isalnum() or title[j] == "-"):
                j += 1
            word = title[i:j]
            if word in PROTECT_ACRONYMS:
                result.append("{" + word + "}")
            else:
                result.append(word)
            i = j
            continue
        result.append(ch)
        i += 1
    return "".join(result)


def format_bibtex_entry(
    key: str,
    entry_type: str,
    fields: dict[str, str],
    *,
    protect_titles: bool = True,
) -> str:
    order = [
        "title",
        "author",
        "booktitle",
        "journal",
        "year",
        "month",
        "volume",
        "number",
        "pages",
        "publisher",
        "doi",
        "url",
        "eprint",
        "archiveprefix",
        "primaryclass",
        "note",
    ]
    lines = [f"@{entry_type}{{{key},"]
    seen: set[str] = set()
    for f in order:
        val = fields.get(f, "")
        if not val:
            continue
        seen.add(f)
        if f == "title" and protect_titles:
            val = protect_title_acronyms(val)
        lines.append(f"  {f} = {{{val}}},")
    for f, val in sorted(fields.items()):
        if f in seen or not val or f.startswith("_"):
            continue
        lines.append(f"  {f} = {{{val}}},")
    if len(lines) > 1:
        lines[-1] = lines[-1].rstrip(",")
    lines.append("}")
    return "\n".join(lines)


def build_suggested_bibtex(entry: BibEntry, cand: Candidate) -> str:
    """Build a clean suggested BibTeX record preserving the original cite key."""
    etype = cand.entry_type or entry.entry_type or "inproceedings"
    if cand.booktitle and not cand.journal:
        etype = "inproceedings"
    elif cand.journal and not cand.booktitle:
        etype = "article"

    fields: dict[str, str] = {}
    title = cand.title or entry.title
    if title:
        # Keep double-braced original if exact same title to respect existing style
        fields["title"] = (
            f"{{{title}}}" if not (title.startswith("{") and title.endswith("}")) else title
        )
    if cand.authors:
        fields["author"] = " and ".join(cand.authors)
    elif entry.author_raw:
        fields["author"] = entry.author_raw

    if etype == "inproceedings":
        fields["booktitle"] = cand.booktitle or cand.venue or entry.get("booktitle")
    elif etype == "article":
        fields["journal"] = cand.journal or cand.venue or entry.get("journal")
    else:
        if entry.get("booktitle"):
            fields["booktitle"] = cand.booktitle or cand.venue or entry.get("booktitle")
        elif entry.get("journal"):
            fields["journal"] = cand.journal or cand.venue or entry.get("journal")

    if cand.year:
        fields["year"] = str(cand.year)
    elif entry.year:
        fields["year"] = entry.year

    for fname, cval in (
        ("volume", cand.volume),
        ("number", cand.number),
        ("pages", cand.pages),
        ("publisher", cand.publisher),
        ("doi", cand.doi),
        ("url", cand.url),
    ):
        val = cval or (
            "" if fname in ("pages", "doi") and cand.is_authoritative else entry.get(fname)
        )
        if val:
            if fname == "pages":
                val = re.sub(r"(?<!-)-(?!-)", "--", val.strip())
            fields[fname] = val
    return format_bibtex_entry(entry.key, etype, fields, protect_titles=False)
