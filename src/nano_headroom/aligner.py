"""CacheAligner: Isolates volatile prompt tokens so LLM provider KV-cache prefixes stay deterministic."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

_VOLATILE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "TIMESTAMP",
        re.compile(
            r"\b\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})\b"
        ),
    ),
    (
        "UUID",
        re.compile(
            r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
        ),
    ),
    (
        "REQ_ID",
        re.compile(r"\b(?:req|trace|span|session|run)_[A-Za-z0-9]{10,36}\b"),
    ),
    (
        "UNIX_EPOCH_MS",
        re.compile(r"(?<![\d.])1[789]\d{8}(?:\d{3})?(?![\d.])"),
    ),
]

TAIL_SEPARATOR = "\n\n--- [Dynamic Context Tail (KV-Cache Isolated)] ---\n"


@dataclass(frozen=True)
class AlignedPrompt:
    """Result of stabilizing a prompt for provider KV-cache prefix hits."""

    aligned_text: str
    static_prefix: str
    dynamic_tail: str
    prefix_sha256: str
    extracted_count: int
    stable_prefix_ratio: float


class CacheAligner:
    """Extracts volatile timestamps, UUIDs, and request IDs out of static prompt prefixes.

    When system or tool headers embed dynamic timestamps or per-request trace IDs near line 1,
    every turn invalidates 100% of downstream LLM KV-cache blocks. CacheAligner replaces those
    volatile spans with deterministic slot markers (`{{DYNAMIC_TIMESTAMP_1}}`) and appends their
    live values in an isolated trailing footer.
    """

    def align(self, prompt: str) -> AlignedPrompt:
        if not prompt:
            empty_hash = hashlib.sha256(b"").hexdigest()[:16]
            return AlignedPrompt(
                aligned_text="",
                static_prefix="",
                dynamic_tail="",
                prefix_sha256=empty_hash,
                extracted_count=0,
                stable_prefix_ratio=1.0,
            )

        # Collect all non-overlapping volatile matches ordered by start offset
        candidates: list[tuple[int, int, str, str]] = []
        for kind, pattern in _VOLATILE_PATTERNS:
            for match in pattern.finditer(prompt):
                candidates.append((match.start(), match.end(), kind, match.group(0)))

        candidates.sort(key=lambda item: (item[0], -(item[1] - item[0])))

        accepted: list[tuple[int, int, str, str]] = []
        cursor = -1
        for start, end, kind, raw_val in candidates:
            if start >= cursor:
                accepted.append((start, end, kind, raw_val))
                cursor = end

        if not accepted:
            prefix_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
            return AlignedPrompt(
                aligned_text=prompt,
                static_prefix=prompt,
                dynamic_tail="",
                prefix_sha256=prefix_hash,
                extracted_count=0,
                stable_prefix_ratio=1.0,
            )

        pieces: list[str] = []
        bindings: list[str] = []
        counters: dict[str, int] = {}
        last_pos = 0

        for start, end, kind, raw_val in accepted:
            pieces.append(prompt[last_pos:start])
            idx = counters.get(kind, 0) + 1
            counters[kind] = idx
            placeholder = f"{{{{DYNAMIC_{kind}_{idx}}}}}"
            pieces.append(placeholder)
            bindings.append(f"{placeholder} = {raw_val}")
            last_pos = end

        pieces.append(prompt[last_pos:])
        static_prefix = "".join(pieces)
        dynamic_tail = TAIL_SEPARATOR + "\n".join(bindings)
        aligned_text = static_prefix + dynamic_tail
        prefix_hash = hashlib.sha256(static_prefix.encode("utf-8")).hexdigest()[:16]
        ratio = round(len(static_prefix) / max(1, len(aligned_text)), 4)

        return AlignedPrompt(
            aligned_text=aligned_text,
            static_prefix=static_prefix,
            dynamic_tail=dynamic_tail,
            prefix_sha256=prefix_hash,
            extracted_count=len(accepted),
            stable_prefix_ratio=ratio,
        )
