"""CCRStore: Content-Addressed Reversible Vault backed by SQLite WAL + zlib."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_JSON_PATH_TOKEN_RE = re.compile(r"([A-Za-z0-9_-]+)|\[(\d+)\]")


@dataclass
class CCRRecord:
    """Metadata and payload record stored in the CCR vault."""

    hash_id: str
    full_sha256: str
    modality: str
    source: str
    raw_chars: int
    compressed_chars: int
    raw_tokens: int
    compressed_tokens: int
    compressed_text: str
    metadata: dict[str, Any]
    created_at: float
    access_count: int


class CCRStore:
    """SQLite WAL + zlib store providing lossless retrieval, slicing, and in-vault regex grep."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            parent = Path(self.db_path).expanduser().resolve().parent
            parent.mkdir(parents=True, exist_ok=True)
            self.db_path = str(Path(self.db_path).expanduser().resolve())
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def __enter__(self) -> CCRStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS ccr_vault (
                hash_id TEXT PRIMARY KEY,
                full_sha256 TEXT NOT NULL UNIQUE,
                modality TEXT NOT NULL,
                source TEXT NOT NULL,
                raw_zlib BLOB NOT NULL,
                compressed_text TEXT NOT NULL,
                raw_chars INTEGER NOT NULL,
                compressed_chars INTEGER NOT NULL,
                raw_tokens INTEGER NOT NULL,
                compressed_tokens INTEGER NOT NULL,
                metadata_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                last_accessed_at REAL NOT NULL,
                access_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_ccr_created ON ccr_vault(created_at DESC);
            """
        )
        self._conn.commit()

    @staticmethod
    def normalize_hash_ref(ref: str) -> str:
        cleaned = ref.strip()
        if cleaned.startswith("ccr://"):
            cleaned = cleaned[len("ccr://") :]
        return cleaned.strip().lower()

    def put(
        self,
        raw_text: str,
        compressed_text: str,
        modality: str,
        raw_tokens: int,
        compressed_tokens: int,
        source: str = "inline",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        raw_bytes = raw_text.encode("utf-8")
        full_sha = hashlib.sha256(raw_bytes).hexdigest()

        existing = self._conn.execute(
            "SELECT hash_id FROM ccr_vault WHERE full_sha256 = ?",
            (full_sha,),
        ).fetchone()
        now = time.time()
        if existing:
            hash_id = str(existing["hash_id"])
            self._conn.execute(
                """
                UPDATE ccr_vault
                SET compressed_text = ?, compressed_chars = ?, compressed_tokens = ?,
                    metadata_json = ?, last_accessed_at = ?
                WHERE hash_id = ?
                """,
                (
                    compressed_text,
                    len(compressed_text),
                    compressed_tokens,
                    json.dumps(metadata or {}, ensure_ascii=False),
                    now,
                    hash_id,
                ),
            )
            self._conn.commit()
            return hash_id

        # Collision-safe short hash prefix (12 hex chars default, expanding if needed)
        prefix_len = 12
        hash_id = full_sha[:prefix_len]
        while self._conn.execute("SELECT 1 FROM ccr_vault WHERE hash_id = ?", (hash_id,)).fetchone():
            prefix_len += 2
            hash_id = full_sha[:prefix_len]

        raw_zlib = zlib.compress(raw_bytes, level=6)
        self._conn.execute(
            """
            INSERT INTO ccr_vault (
                hash_id, full_sha256, modality, source, raw_zlib, compressed_text,
                raw_chars, compressed_chars, raw_tokens, compressed_tokens,
                metadata_json, created_at, last_accessed_at, access_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                hash_id,
                full_sha,
                modality,
                source,
                raw_zlib,
                compressed_text,
                len(raw_text),
                len(compressed_text),
                raw_tokens,
                compressed_tokens,
                json.dumps(metadata or {}, ensure_ascii=False),
                now,
                now,
            ),
        )
        self._conn.commit()
        return hash_id

    def _resolve_row(self, ref: str) -> sqlite3.Row:
        norm = self.normalize_hash_ref(ref)
        row = self._conn.execute(
            "SELECT * FROM ccr_vault WHERE hash_id = ? OR full_sha256 = ?",
            (norm, norm),
        ).fetchone()
        if row is None and len(norm) >= 6:
            matches = self._conn.execute(
                "SELECT * FROM ccr_vault WHERE hash_id LIKE ? OR full_sha256 LIKE ? LIMIT 2",
                (f"{norm}%", f"{norm}%"),
            ).fetchall()
            if len(matches) == 1:
                row = matches[0]
            elif len(matches) > 1:
                raise KeyError(f"Ambiguous CCR hash prefix '{ref}'; provide more characters.")
        if row is None:
            raise KeyError(f"CCR artifact not found for '{ref}'.")

        self._conn.execute(
            "UPDATE ccr_vault SET access_count = access_count + 1, last_accessed_at = ? WHERE hash_id = ?",
            (time.time(), row["hash_id"]),
        )
        self._conn.commit()
        return row

    def retrieve(
        self,
        ref: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
        offset: int | None = None,
        limit: int | None = None,
        json_path: str | None = None,
    ) -> dict[str, Any]:
        """Losslessly restore full payload or extract a surgical slice from the CCR vault."""
        row = self._resolve_row(ref)
        raw_text = zlib.decompress(row["raw_zlib"]).decode("utf-8")
        modality = str(row["modality"])
        hash_id = str(row["hash_id"])

        if json_path:
            extracted = self._extract_json_path(raw_text, modality, json_path)
            return {
                "uri": f"ccr://{hash_id}",
                "modality": modality,
                "mode": "json_path",
                "json_path": json_path,
                "content": json.dumps(extracted, ensure_ascii=False, indent=2),
            }

        if offset is not None or limit is not None:
            sliced_items, total_items = self._slice_records(raw_text, modality, offset or 0, limit or 20)
            return {
                "uri": f"ccr://{hash_id}",
                "modality": modality,
                "mode": "record_slice",
                "offset": offset or 0,
                "limit": limit or 20,
                "total_items": total_items,
                "returned_items": len(sliced_items),
                "content": json.dumps(sliced_items, ensure_ascii=False, indent=2),
            }

        if start_line is not None or end_line is not None:
            all_lines = raw_text.splitlines()
            s_ln = max(1, start_line or 1)
            e_ln = min(len(all_lines), end_line or len(all_lines))
            selected = all_lines[s_ln - 1 : e_ln]
            return {
                "uri": f"ccr://{hash_id}",
                "modality": modality,
                "mode": "line_slice",
                "start_line": s_ln,
                "end_line": e_ln,
                "total_lines": len(all_lines),
                "content": "\n".join(selected),
            }

        return {
            "uri": f"ccr://{hash_id}",
            "full_sha256": str(row["full_sha256"]),
            "modality": modality,
            "mode": "full",
            "raw_chars": int(row["raw_chars"]),
            "content": raw_text,
        }

    def grep(
        self,
        ref: str,
        pattern: str,
        *,
        context_lines: int = 1,
        max_matches: int = 20,
        case_sensitive: bool = False,
    ) -> dict[str, Any]:
        """Search inside a cached raw CCR payload without loading the full payload into context."""
        row = self._resolve_row(ref)
        raw_text = zlib.decompress(row["raw_zlib"]).decode("utf-8")
        modality = str(row["modality"])
        hash_id = str(row["hash_id"])
        flags = 0 if case_sensitive else re.IGNORECASE
        regex = re.compile(pattern, flags)

        # Structured record search for JSON arrays / JSONL
        if modality in ("json", "jsonl"):
            records = self._try_load_records(raw_text, modality)
            if records is not None:
                matched_records: list[dict[str, Any]] = []
                total_hits = 0
                for idx, rec in enumerate(records):
                    serialized = json.dumps(rec, ensure_ascii=False)
                    if regex.search(serialized):
                        total_hits += 1
                        if len(matched_records) < max_matches:
                            matched_records.append({"__idx__": idx, "record": rec})
                return {
                    "uri": f"ccr://{hash_id}",
                    "modality": modality,
                    "pattern": pattern,
                    "total_matches": total_hits,
                    "matches": matched_records,
                }

        lines = raw_text.splitlines()
        hit_indices = [i for i, ln in enumerate(lines) if regex.search(ln)]
        windows: list[dict[str, Any]] = []
        for idx in hit_indices[:max_matches]:
            s = max(0, idx - context_lines)
            e = min(len(lines) - 1, idx + context_lines)
            snippet = "\n".join(f"L{ln_no + 1}: {lines[ln_no]}" for ln_no in range(s, e + 1))
            windows.append({"line": idx + 1, "snippet": snippet})

        return {
            "uri": f"ccr://{hash_id}",
            "modality": modality,
            "pattern": pattern,
            "total_matches": len(hit_indices),
            "matches": windows,
        }

    def stats(self) -> dict[str, Any]:
        agg = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_artifacts,
                COALESCE(SUM(raw_tokens), 0) AS total_raw_tokens,
                COALESCE(SUM(compressed_tokens), 0) AS total_compressed_tokens,
                COALESCE(SUM(raw_chars), 0) AS total_raw_chars,
                COALESCE(SUM(LENGTH(raw_zlib)), 0) AS vault_disk_bytes,
                COALESCE(SUM(access_count), 0) AS total_retrievals
            FROM ccr_vault
            """
        ).fetchone()

        by_mod_rows = self._conn.execute(
            """
            SELECT modality, COUNT(*) AS count,
                   SUM(raw_tokens) AS raw_tokens,
                   SUM(compressed_tokens) AS compressed_tokens
            FROM ccr_vault
            GROUP BY modality
            ORDER BY raw_tokens DESC
            """
        ).fetchall()

        raw_tok = int(agg["total_raw_tokens"])
        comp_tok = int(agg["total_compressed_tokens"])
        saved_tok = max(0, raw_tok - comp_tok)
        savings_pct = round((saved_tok / raw_tok) * 100.0, 1) if raw_tok > 0 else 0.0

        by_modality = []
        for r in by_mod_rows:
            rt = int(r["raw_tokens"])
            ct = int(r["compressed_tokens"])
            by_modality.append(
                {
                    "modality": str(r["modality"]),
                    "count": int(r["count"]),
                    "raw_tokens": rt,
                    "compressed_tokens": ct,
                    "savings_pct": round(((rt - ct) / rt) * 100.0, 1) if rt > 0 else 0.0,
                }
            )

        return {
            "vault_path": self.db_path,
            "total_artifacts": int(agg["total_artifacts"]),
            "total_raw_tokens": raw_tok,
            "total_compressed_tokens": comp_tok,
            "tokens_saved": saved_tok,
            "savings_pct": savings_pct,
            "total_raw_chars": int(agg["total_raw_chars"]),
            "vault_zlib_bytes": int(agg["vault_disk_bytes"]),
            "total_retrievals": int(agg["total_retrievals"]),
            "by_modality": by_modality,
        }

    def prune(self, *, max_items: int = 200) -> int:
        rows = self._conn.execute(
            "SELECT hash_id FROM ccr_vault ORDER BY last_accessed_at DESC LIMIT -1 OFFSET ?",
            (max(0, max_items),),
        ).fetchall()
        if not rows:
            return 0
        ids = [(r["hash_id"],) for r in rows]
        self._conn.executemany("DELETE FROM ccr_vault WHERE hash_id = ?", ids)
        self._conn.commit()
        return len(ids)

    @staticmethod
    def _try_load_records(raw_text: str, modality: str) -> list[Any] | None:
        if modality == "jsonl":
            out = []
            for ln in raw_text.splitlines():
                if ln.strip():
                    try:
                        out.append(json.loads(ln))
                    except json.JSONDecodeError:
                        return None
            return out
        if modality == "json":
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError:
                return None
            if isinstance(parsed, list):
                return parsed
            if isinstance(parsed, dict):
                list_fields = [(k, v) for k, v in parsed.items() if isinstance(v, list)]
                if list_fields:
                    return max(list_fields, key=lambda kv: len(kv[1]))[1]
        return None

    def _slice_records(self, raw_text: str, modality: str, offset: int, limit: int) -> tuple[list[Any], int]:
        records = self._try_load_records(raw_text, modality)
        if records is None:
            lines = raw_text.splitlines()
            start = max(0, offset)
            return lines[start : start + max(1, limit)], len(lines)
        start = max(0, offset)
        return records[start : start + max(1, limit)], len(records)

    @staticmethod
    def _extract_json_path(raw_text: str, modality: str, json_path: str) -> Any:
        if modality == "jsonl":
            current: Any = [json.loads(ln) for ln in raw_text.splitlines() if ln.strip()]
        else:
            current = json.loads(raw_text)

        cleaned = json_path.strip()
        if cleaned.startswith("$"):
            cleaned = cleaned[1:].lstrip(".")
        if not cleaned:
            return current

        for match in _JSON_PATH_TOKEN_RE.finditer(cleaned):
            key_tok, idx_tok = match.group(1), match.group(2)
            if key_tok is not None:
                if not isinstance(current, dict) or key_tok not in current:
                    raise KeyError(f"Key '{key_tok}' not found while resolving '{json_path}'.")
                current = current[key_tok]
            elif idx_tok is not None:
                i = int(idx_tok)
                if not isinstance(current, list) or i < 0 or i >= len(current):
                    raise IndexError(f"Index [{i}] out of range while resolving '{json_path}'.")
                current = current[i]
        return current
