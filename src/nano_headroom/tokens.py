"""Deterministic, offline token estimation calibrated for JSON, logs, stack traces, and prose."""

from __future__ import annotations

import re

_TOKEN_CHUNK_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]{0,15}"
    r"|\d{1,4}"
    r"|[\u4e00-\u9fff]"
    r"|[^\sA-Za-z0-9_\u4e00-\u9fff]"
)


def estimate_tokens(text: str) -> int:
    """Estimate BPE token count deterministically without network-downloaded tokenizers.

    Combines lexical chunk counting (identifiers, 4-digit numeric groups, punctuation,
    and CJK characters) with byte-length bounds so structured JSON and log lines are
    accurately costed.
    """
    if not text:
        return 0
    if len(text) <= 32_000:
        lexical = len(_TOKEN_CHUNK_RE.findall(text))
        char_floor = max(1, (len(text) + 4) // 5)
        return max(lexical, char_floor)
    # Fast sampling path for multi-megabyte payloads
    sample = text[:16_000] + text[-16_000:]
    sample_tokens = len(_TOKEN_CHUNK_RE.findall(sample))
    density = sample_tokens / max(1, len(sample))
    return max(1, int(round(len(text) * density)))


def compute_savings_pct(raw_tokens: int, compressed_tokens: int) -> float:
    """Return percentage reduction from raw_tokens to compressed_tokens (e.g., 91.4 for -91.4%)."""
    if raw_tokens <= 0:
        return 0.0
    saved = raw_tokens - compressed_tokens
    return round((saved / raw_tokens) * 100.0, 1)


def format_token_delta(raw_tokens: int, compressed_tokens: int) -> str:
    """Format token delta as a concise human-readable badge."""
    pct = compute_savings_pct(raw_tokens, compressed_tokens)
    sign = "-" if pct >= 0 else "+"
    return f"{raw_tokens:,} -> {compressed_tokens:,} tok ({sign}{abs(pct):.1f}%)"
