# bib-checker

[![CI](https://github.com/poco-ai/bib-checker/actions/workflows/ci.yml/badge.svg)](https://github.com/poco-ai/bib-checker/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib)-brightgreen)
![License](https://img.shields.io/badge/license-MIT-green)

**Zero-dependency, multi-source BibTeX verification, hallucination detection, retraction auditing, and preprint-to-venue upgrade checker** for academic papers (ACL / EMNLP / NeurIPS / ICML / ICLR / CVPR / ECCV / MICCAI / medical journals & arXiv).

零外部运行时依赖（纯 Python 3.10+ 标准库）的论文 `.bib` 多源交叉核查工具：支持幻觉排查、逐位作者核对、撤稿检测、预印本→正式发表升级发现、`.tex` 递归引用体检与离线 `lint`。

> 📖 Complete step-by-step guide (中文教程 + English workflows): **[docs/TUTORIAL.md](docs/TUTORIAL.md)**

---

## Quick Start (`uvx` / `uv` / `pipx`)

Run directly from GitHub with **[`uvx`](https://docs.astral.sh/uv/guides/tools/)** — no manual clone or virtualenv required:

```bash
# 1. Offline fast lint (syntax, duplicates, missing/uncited cite keys, bad DOIs)
uvx --from git+https://github.com/poco-ai/bib-checker bib-checker lint \
  --bib references.bib --tex main.tex

# 2. Full online multi-source verification + preprint upgrade + retraction check
uvx --from git+https://github.com/poco-ai/bib-checker bib-checker check \
  --bib references.bib --tex main.tex --out-dir bib-checker-reports
```

Or install as a persistent CLI tool:

```bash
uv tool install git+https://github.com/poco-ai/bib-checker
# or: pipx install git+https://github.com/poco-ai/bib-checker

bib-checker --version
bib-checker check --bib references.bib --tex main.tex
```

Multiple `.bib` files & optional `rebiber` offline index (376k+ DBLP & ACL Anthology records, zero rate limits):

```bash
bib-checker check \
  --bib references.bib extra.bib \
  --tex main.tex \
  --rebiber-data /path/to/rebiber/rebiber/data \
  --out-dir bib-checker-reports \
  --fail-on critical
```

---

## Why `bib-checker`?

Inspired by and synthesizing the best engineering ideas from:

| Inspiration | What `bib-checker` adopts |
|---|---|
| [MLNLP-World/Paper-BibChecker](https://github.com/MLNLP-World/Paper-BibChecker) | Conservative multi-source verification, recursive `.tex` citation scanning (missing/uncited keys), arXiv v1 vs latest check, structured `_issues.json` |
| [merfanian/Bibtex-Verifier](https://github.com/merfanian/Bibtex-Verifier) | Crossref Retraction Watch (`updated-by`) checks, duplicate key/paper lint, `10.48550/arXiv.*` handling, severity-graded diffs, non-paper detection |
| [yuchenlin/rebiber](https://github.com/yuchenlin/rebiber) | Offline SQLite index over `rebiber`'s DBLP + ACL Anthology JSON DB (sidesteps DBLP anti-bot gates), title acronym protection |
| [rikochyou/refchecker](https://github.com/rikochyou/refchecker) | Biomedical coverage (Europe PMC + PubMed E-utilities), Markdown / CSV / JSON reports |
| [Ferry-Li/VeriBib](https://github.com/Ferry-Li/VeriBib) | Partial-hallucination detection (real title + wrong/missing/extra/reordered authors, wrong venue/track, wrong DOI/pages) & suggested BibTeX patches |
| [hqsandbox/True-Citation](https://github.com/hqsandbox/True-Citation) | `.tex`-scoped checking and multi-format reporting |

### Key Strengths Beyond Single Tools
- **Never stops early on arXiv**: Even when an arXiv entry matches perfectly, `bib-checker` actively searches for peer-reviewed upgrades across `rebiber`, latest ACL Anthology volumes (`EMNLP 2026` / `TACL`), OpenAlex arXiv-DOI reverse lookup (catches **renamed** published versions!), Crossref (excluding `posted-content`), Semantic Scholar batch + search, OpenReview v2/v1 (`dblp.org/-/record` mirrors), and arXiv `journal_ref`/`comment`.
- **Direct ACL Anthology `.bib` verification**: Catches subtle official differences including track mismatches (`Findings of ACL` vs `ACL`, `Workshop` vs `Main`) and DOI conventions (e.g., `EMNLP 2026` omitting `/v1/`).
- **Strict author verification**: Checks **every** author for missing, extra/fabricated, reordered (especially first-author swaps), and spelling-variant names while tolerating initials, accents, compound surnames, and `and others`.
- **Retraction auditing**: Batch checks Crossref Retraction Watch (`updated-by`) and OpenAlex `is_retracted`.
- **Read-only by default**: Never modifies your `.bib` or `.tex` files; outputs reports and suggested BibTeX patches to `--out-dir`.

---

## Optional API Keys (Recommended)

`bib-checker` works out of the box with zero keys (Crossref, ACL Anthology, arXiv, DataCite, OpenReview v2/v1, Europe PMC, PubMed, direct URLs). Adding free keys unlocks much stronger coverage and rate limits:

```bash
cp .env.example .env
```

| Variable | Purpose | Free Key |
|---|---|---|
| `OPENALEX_API_KEY` | Reverse-lookup published versions of arXiv papers (even renamed), title search, `is_retracted` | [OpenAlex Docs](https://help.openalex.org/api/authentication/) |
| `S2_API_KEY` (or `SEMANTIC_SCHOLAR_API_KEY`) | Fast batch lookup (`/paper/batch`) & title search (1 req/s rate limit) | [Semantic Scholar Form](https://www.semanticscholar.org/product/api#api-key-form) |
| `GITHUB_TOKEN` | Higher rate limits when validating `github.com` links | GitHub Settings |
| `CROSSREF_EMAIL` | Crossref polite-pool `User-Agent` contact email | Your email |
| `REBIBER_DATA_DIR` | Default path to `rebiber/rebiber/data` | [yuchenlin/rebiber](https://github.com/yuchenlin/rebiber) |

### Privacy & Security
- API keys are sent **exclusively in HTTP headers** (`Authorization: Bearer` for OpenAlex, `x-api-key` for Semantic Scholar) — never in URL query strings, SQLite cache, logs, or generated reports.
- Only individual public bibliographic identifiers (title, DOI, arXiv ID) are queried; your full `.tex` / `.bib` files never leave your machine.
- Does **not** bypass bot challenges (e.g., `dblp.org` Anubis verification). Use `rebiber`'s offline DB and OpenReview v1's `dblp.org/-/record` mirror instead.
- HTTP cache stores under `~/.cache/bib-checker` (or `$XDG_CACHE_HOME/bib-checker`) and never caches `429` / `5xx` errors.

---

## Output Files & Statuses

Each `check` run creates 4 files in `--out-dir`:
- `<name>_report.md` — human-readable Markdown report with field diffs & suggested BibTeX
- `<name>_issues.json` — compact JSON of flagged / upgrade / unconfirmed items
- `<name>_full.json` — full audit payload for every entry
- `<name>_summary.csv` — spreadsheet-friendly summary table

Statuses: `verified` · `upgrade_available` · `needs_review` · `likely_hallucination` · `unconfirmed` · `uncheckable`

---

## Development

```bash
git clone https://github.com/poco-ai/bib-checker.git
cd bib-checker
uv venv && uv pip install -e ".[dev]"
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/pytest
```

## License

MIT — see [LICENSE](LICENSE).
