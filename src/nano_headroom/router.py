"""ContentRouter: Deterministic modality detection for agent tool outputs and payloads."""

from __future__ import annotations

import csv
import io
import json
import re
from enum import Enum

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_PYTHON_TB_RE = re.compile(r"Traceback \(most recent call last\):")
_PYTEST_FAIL_RE = re.compile(r"^={3,}\s+(FAILURES|ERRORS)\s+={3,}", re.MULTILINE)
_JS_STACK_RE = re.compile(r"^\s+at\s+[^\n]+\([^\n]+:\d+:\d+\)", re.MULTILINE)
_RUST_GO_PANIC_RE = re.compile(r"(thread '[^']+' panicked at|^goroutine \d+ \[running\]:)", re.MULTILINE)
_PY_FRAME_RE = re.compile(r'^\s*File "[^"]+", line \d+, in ', re.MULTILINE)

_LOG_LINE_RE = re.compile(
    r"^(\[?\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}"
    r"|\w{3}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}"
    r"|\d{2}:\d{2}:\d{2}[.,]\d{3}"
    r"|\[?(DEBUG|INFO|WARN|WARNING|ERROR|FATAL|CRITICAL|TRACE)\]?[\s:|])",
    re.IGNORECASE,
)


class Modality(str, Enum):
    """Supported payload modalities routed to specialized crushers."""

    JSON = "json"
    JSONL = "jsonl"
    TRACEBACK = "traceback"
    LOG = "log"
    CSV = "csv"
    TEXT = "text"


def strip_ansi(text: str) -> str:
    """Remove terminal ANSI color/cursor escape codes."""
    return _ANSI_ESCAPE_RE.sub("", text)


class ContentRouter:
    """Inspects inbound payloads and routes them to the optimal reversible crusher."""

    def detect(self, payload: str, hint: str | None = None) -> Modality:
        """Classify raw payload string into a Modality."""
        if hint:
            normalized = hint.strip().lower()
            for item in Modality:
                if item.value == normalized:
                    return item

        cleaned = strip_ansi(payload).strip()
        if not cleaned:
            return Modality.TEXT

        # 1. Check JSON object / array
        if cleaned[0] in ("{", "[") and cleaned[-1] in ("}", "]"):
            try:
                parsed = json.loads(cleaned)
                if isinstance(parsed, (dict, list)):
                    return Modality.JSON
            except json.JSONDecodeError:
                pass

        lines = [ln for ln in cleaned.splitlines() if ln.strip()]

        # 2. Check JSON Lines (JSONL / NDJSON)
        if len(lines) >= 3 and all(ln.lstrip().startswith("{") for ln in lines[: min(8, len(lines))]):
            valid_jsonl = 0
            for ln in lines[: min(8, len(lines))]:
                try:
                    if isinstance(json.loads(ln), dict):
                        valid_jsonl += 1
                except json.JSONDecodeError:
                    break
            if valid_jsonl >= 3:
                return Modality.JSONL

        # 3. Check Stack Traces / Test Failures (higher priority than generic logs)
        if (
            _PYTHON_TB_RE.search(cleaned)
            or _PYTEST_FAIL_RE.search(cleaned)
            or _RUST_GO_PANIC_RE.search(cleaned)
            or len(_PY_FRAME_RE.findall(cleaned)) >= 3
            or len(_JS_STACK_RE.findall(cleaned)) >= 3
        ):
            return Modality.TRACEBACK

        # 4. Check Structured / Semi-structured Logs
        if len(lines) >= 4:
            sample = lines[: min(40, len(lines))]
            log_hits = sum(1 for ln in sample if _LOG_LINE_RE.search(ln.lstrip()))
            if log_hits / len(sample) >= 0.35:
                return Modality.LOG

        # 5. Check Tabular CSV / TSV
        if len(lines) >= 4 and self._looks_like_delimited_table(lines[: min(20, len(lines))]):
            return Modality.CSV

        return Modality.TEXT

    @staticmethod
    def _looks_like_delimited_table(sample_lines: list[str]) -> bool:
        for delimiter in (",", "\t"):
            if delimiter not in sample_lines[0]:
                continue
            try:
                reader = csv.reader(io.StringIO("\n".join(sample_lines)), delimiter=delimiter)
                widths = [len(row) for row in reader if row]
            except csv.Error:
                continue
            if len(widths) >= 4 and widths[0] >= 3 and len(set(widths)) == 1:
                # Ensure header isn't prose sentences with equal comma counts by chance
                header_cells = sample_lines[0].split(delimiter)
                if all(len(cell.strip()) <= 48 for cell in header_cells):
                    return True
        return False
