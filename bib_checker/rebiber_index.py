"""Offline local index built from rebiber's bundled DBLP & ACL Anthology JSON databases.

This provides instant (<1 ms) lookup of official peer-reviewed venue records
for preprint->published upgrade detection and verification without hitting
DBLP's live anti-bot wall.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from pathlib import Path

from .matching import is_preprint_venue, normalize_text, split_authors
from .models import Candidate
from .parser import parse_bib_text_single


def _rebiber_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]", "", normalize_text(title))


def _strip_year_suffix(author: str) -> str:
    return re.sub(r"\s+\d{4}(?:-\d{4})?$", "", author).strip()


class RebiberIndex:
    """SQLite-backed index of rebiber's JSON bibliography database."""

    def __init__(self, sqlite_path: str | Path) -> None:
        self.sqlite_path = Path(sqlite_path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.sqlite_path), check_same_thread=False)
        self._count = self._conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]

    @property
    def count(self) -> int:
        return int(self._count)

    def close(self) -> None:
        self._conn.close()

    @classmethod
    def build_or_open(
        cls,
        rebiber_data_dir: str | Path,
        cache_sqlite_path: str | Path,
        *,
        rebuild: bool = False,
    ) -> RebiberIndex:
        data_dir = Path(rebiber_data_dir)
        sqlite_path = Path(cache_sqlite_path)
        if not data_dir.is_dir():
            raise FileNotFoundError(f"rebiber data dir not found: {data_dir}")

        json_files = sorted(data_dir.glob("*.json"))
        marker = f"{len(json_files)}:{max((p.stat().st_mtime_ns for p in json_files), default=0)}"

        if sqlite_path.is_file() and not rebuild:
            try:
                conn = sqlite3.connect(str(sqlite_path))
                row = conn.execute("SELECT value FROM meta WHERE key = 'signature'").fetchone()
                cnt = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
                conn.close()
                if row and row[0] == marker and cnt > 0:
                    return cls(sqlite_path)
            except Exception:
                pass

        sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        if sqlite_path.exists():
            sqlite_path.unlink()

        conn = sqlite3.connect(str(sqlite_path))
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """
        )
        conn.execute(
            """
            CREATE TABLE entries (
                norm_key TEXT NOT NULL,
                prefix_key TEXT NOT NULL,
                src_file TEXT NOT NULL,
                entry_type TEXT NOT NULL,
                bib_key TEXT NOT NULL,
                title TEXT NOT NULL,
                authors_json TEXT NOT NULL,
                year INTEGER,
                venue TEXT NOT NULL,
                pages TEXT NOT NULL,
                volume TEXT NOT NULL,
                number TEXT NOT NULL,
                doi TEXT NOT NULL,
                url TEXT NOT NULL,
                acl_id TEXT NOT NULL,
                is_preprint INTEGER NOT NULL
            )
            """
        )
        batch: list[tuple] = []
        for jf in json_files:
            # Skip non-dict / helper JSON if any
            if (
                jf.name.endswith(".bib.json")
                or jf.name.startswith("acl_")
                or jf.name.endswith(".json")
            ):
                pass
            try:
                raw = json.loads(jf.read_text(encoding="utf-8", errors="ignore"))
            except Exception:
                continue
            if not isinstance(raw, dict):
                continue
            # Prefer non-corr/non-preprint; skip CoRR if present
            src_name = jf.name
            for _k, lines in raw.items():
                if not isinstance(lines, list) or not lines:
                    continue
                bib_text = "".join(str(x) for x in lines)
                parsed = parse_bib_text_single(bib_text)
                if not parsed:
                    continue
                title = parsed.get("title", "")
                if not title:
                    continue
                nk = _rebiber_key(title)
                if not nk:
                    continue
                pk = nk[:24]
                authors = [_strip_year_suffix(a) for a in split_authors(parsed.get("author", ""))]
                year_m = re.search(r"\b(19|20)\d{2}\b", parsed.get("year", ""))
                year = int(year_m.group(0)) if year_m else None
                venue = parsed.get("booktitle") or parsed.get("journal") or ""
                doi = (
                    re.sub(r"^https?://(?:dx\.)?doi\.org/", "", parsed.get("doi", ""), flags=re.I)
                    .lower()
                    .strip()
                )
                url = parsed.get("url", "")
                bib_key = parsed.get("_key", "")
                acl_id = ""
                if "aclanthology.org/" in url.lower():
                    m = re.search(r"aclanthology\.org/([A-Za-z0-9.\-_]+)", url, re.I)
                    if m:
                        acl_id = m.group(1)
                elif "10.18653/v1/" in doi:
                    acl_id = doi.split("10.18653/v1/", 1)[1]
                pre = 1 if (not venue or is_preprint_venue(venue) or "10.48550/arxiv" in doi) else 0
                batch.append(
                    (
                        nk,
                        pk,
                        src_name,
                        parsed.get("_entry_type", ""),
                        bib_key,
                        title,
                        json.dumps(authors, ensure_ascii=False),
                        year,
                        venue,
                        parsed.get("pages", ""),
                        parsed.get("volume", ""),
                        parsed.get("number", ""),
                        doi,
                        url,
                        acl_id,
                        pre,
                    )
                )
                if len(batch) >= 5000:
                    conn.executemany(
                        "INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        batch,
                    )
                    batch.clear()
        if batch:
            conn.executemany(
                "INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                batch,
            )
            batch.clear()
        conn.execute("CREATE INDEX idx_norm_key ON entries(norm_key)")
        conn.execute("CREATE INDEX idx_prefix_key ON entries(prefix_key)")
        conn.execute("INSERT INTO meta(key, value) VALUES ('signature', ?)", (marker,))
        conn.commit()
        conn.close()
        return cls(sqlite_path)

    def _row_to_candidate(self, row: tuple) -> Candidate:
        (
            _nk,
            _pk,
            src_file,
            entry_type,
            bib_key,
            title,
            authors_json,
            year,
            venue,
            pages,
            volume,
            number,
            doi,
            url,
            acl_id,
            is_pre,
        ) = row
        authors = json.loads(authors_json)
        return Candidate(
            source="rebiber",
            title=title,
            authors=authors,
            year=year,
            venue=venue,
            booktitle=venue if entry_type == "inproceedings" else "",
            journal=venue if entry_type == "article" else "",
            pages=pages,
            volume=volume,
            number=number,
            doi=doi,
            acl_id=acl_id,
            url=url,
            identifier=acl_id or doi or bib_key,
            is_preprint=bool(is_pre),
            is_authoritative=not bool(is_pre),
            entry_type=entry_type,
            raw={"rebiber_key": bib_key, "rebiber_file": src_file},
        )

    def lookup_title(self, title: str, *, include_preprints: bool = False) -> list[Candidate]:
        nk = _rebiber_key(title)
        if not nk:
            return []
        with self._lock:
            rows = self._conn.execute("SELECT * FROM entries WHERE norm_key = ?", (nk,)).fetchall()
            if not rows and len(nk) >= 24:
                # Near-match by prefix (catches subtitle changes like "Foo: A New Method")
                pk = nk[:24]
                rows = self._conn.execute(
                    "SELECT * FROM entries WHERE prefix_key = ? LIMIT 15", (pk,)
                ).fetchall()
        cands = [self._row_to_candidate(r) for r in rows]
        if not include_preprints:
            cands = [c for c in cands if not c.is_preprint]
        # Prefer authoritative ACL Anthology over DBLP when both exist (ACL has fuller metadata)
        cands.sort(key=lambda c: (0 if c.acl_id else 1, 0 if c.doi else 1, c.year or 9999))
        return cands
