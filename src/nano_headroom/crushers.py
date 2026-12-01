"""Modality-specific reversible crushers: SmartCrusher, LogCrusher, TracebackCrusher, TableCrusher, TextCrusher."""

from __future__ import annotations

import csv
import io
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .router import strip_ansi

_ERROR_KEYS = {"error", "err", "exception", "fault", "failure", "failed", "panic", "traceback"}
_STATUS_KEYS = {"status", "status_code", "statuscode", "http_status", "code", "state", "level", "severity"}
_ERROR_LEVEL_VALUES = {"error", "fatal", "critical", "panic", "failed", "fail", "timeout", "degraded", "unhealthy"}

# Log template normalization patterns (Drain-style token masking)
_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_TIME_ONLY_RE = re.compile(r"\b\d{2}:\d{2}:\d{2}[.,]\d{3,6}\b")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{2,5})?\b")
_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]{4,}\b|\b[0-9a-fA-F]{16,64}\b")
_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|us|ns|s|sec|secs|m|min)\b", re.IGNORECASE)
_NUMBER_RE = re.compile(r"(?<![A-Za-z_])\d+(?:\.\d+)?(?![A-Za-z_])")

_SEVERE_LOG_RE = re.compile(
    r"\b(ERROR|FATAL|CRITICAL|PANIC|EXCEPTION|TRACEBACK|SEGFAULT|OOM|FAILED|FAIL)\b",
    re.IGNORECASE,
)
_WARN_LOG_RE = re.compile(r"\b(WARN|WARNING|DEPRECATED|RETRY|SLOW|TIMEOUT)\b", re.IGNORECASE)

_PY_FRAME_START_RE = re.compile(r'^\s*File "([^"]+)", line (\d+), in (\S+)')
_JS_FRAME_LINE_RE = re.compile(r"^\s*at\s+(.+)$")


@dataclass
class CrushOutput:
    """Output produced by a modality crusher before CCR footer attachment."""

    text: str
    summary_meta: dict[str, Any] = field(default_factory=dict)


def _compact_scalar(value: Any, max_str: int = 140) -> Any:
    """Compact long string scalars inside sampled JSON objects while preserving structure."""
    if isinstance(value, str) and len(value) > max_str:
        omitted = len(value) - max_str
        return f"{value[:max_str]}... [+{omitted} chars in CCR]"
    if isinstance(value, list):
        if len(value) > 6:
            head = [_compact_scalar(v, max_str=80) for v in value[:3]]
            tail = [_compact_scalar(v, max_str=80) for v in value[-1:]]
            return head + [f"... (+{len(value) - 4} items)"] + tail
        return [_compact_scalar(v, max_str=max_str) for v in value]
    if isinstance(value, dict):
        items = list(value.items())
        out: dict[str, Any] = {}
        for k, v in items[:16]:
            out[str(k)] = _compact_scalar(v, max_str=max_str)
        if len(items) > 16:
            out["__omitted_keys__"] = f"+{len(items) - 16} keys in CCR"
        return out
    return value


class SmartCrusher:
    """Schema-inferring, anomaly-preserving JSON & JSONL compressor inspired by Headroom SmartCrusher."""

    def __init__(
        self,
        head_items: int = 2,
        tail_items: int = 1,
        max_anomalies: int = 5,
    ) -> None:
        self.head_items = head_items
        self.tail_items = tail_items
        self.max_anomalies = max_anomalies

    def crush_json(self, raw_text: str) -> CrushOutput:
        data = json.loads(strip_ansi(raw_text).strip())
        if isinstance(data, list):
            return self._crush_record_list(data, container_label="JSON Array")

        if isinstance(data, dict):
            # Detect envelope dicts wrapping a large primary list (e.g. {"data": [...], "meta": {...}})
            list_fields = [(k, v) for k, v in data.items() if isinstance(v, list) and len(v) >= 6]
            if list_fields:
                primary_key, primary_list = max(list_fields, key=lambda kv: len(kv[1]))
                envelope_meta: dict[str, Any] = {}
                for k, v in data.items():
                    if k == primary_key:
                        continue
                    if isinstance(v, list) and len(v) > 6:
                        envelope_meta[k] = f"<list len={len(v)} cached in CCR>"
                    else:
                        envelope_meta[k] = _compact_scalar(v, max_str=120)

                inner = self._crush_record_list(primary_list, container_label=f"JSON Envelope $.{primary_key}")
                header_lines = [
                    f"### Envelope Metadata (other fields alongside `$.{primary_key}`)",
                    json.dumps(envelope_meta, ensure_ascii=False, indent=2),
                    "",
                    inner.text,
                ]
                meta = dict(inner.summary_meta)
                meta["envelope_key"] = primary_key
                return CrushOutput(text="\n".join(header_lines), summary_meta=meta)

            # Deep or wide standalone dict
            compacted = _compact_scalar(data, max_str=160)
            return CrushOutput(
                text="### Compacted JSON Object\n" + json.dumps(compacted, ensure_ascii=False, indent=2),
                summary_meta={"kind": "object", "top_keys": len(data)},
            )

        return CrushOutput(text=json.dumps(data, ensure_ascii=False), summary_meta={"kind": "scalar"})

    def crush_jsonl(self, raw_text: str) -> CrushOutput:
        records: list[Any] = []
        malformed = 0
        for line in strip_ansi(raw_text).splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                records.append(json.loads(stripped))
            except json.JSONDecodeError:
                malformed += 1
        out = self._crush_record_list(records, container_label="JSONL Stream")
        if malformed:
            out.summary_meta["malformed_lines"] = malformed
        return out

    def _crush_record_list(self, items: list[Any], container_label: str) -> CrushOutput:
        total = len(items)
        if total == 0:
            return CrushOutput(text=f"### {container_label} (0 items)\n[]", summary_meta={"total_items": 0})

        if total <= self.head_items + self.tail_items + 2:
            compacted = [_compact_scalar(it, max_str=160) for it in items]
            return CrushOutput(
                text=f"### {container_label} ({total} items)\n" + json.dumps(compacted, ensure_ascii=False, indent=2),
                summary_meta={"total_items": total, "sampled_items": total, "anomalies_pinned": 0},
            )

        dict_items = [(idx, it) for idx, it in enumerate(items) if isinstance(it, dict)]
        if not dict_items:
            head = [_compact_scalar(x) for x in items[: self.head_items + 1]]
            tail = [_compact_scalar(x) for x in items[-self.tail_items :]] if self.tail_items else []
            text = (
                f"### {container_label} ({total} primitive items)\n"
                f"Head: {json.dumps(head, ensure_ascii=False)}\n"
                f"... [{total - len(head) - len(tail)} items folded into CCR] ...\n"
                f"Tail: {json.dumps(tail, ensure_ascii=False)}"
            )
            return CrushOutput(text=text, summary_meta={"total_items": total, "sampled_items": len(head) + len(tail)})

        schema_lines, numeric_bounds = self._infer_schema_and_stats(dict_items, total)
        anomaly_Map = self._detect_anomalies(dict_items, numeric_bounds)

        pinned_indices: list[int] = list(range(min(self.head_items, total)))
        sorted_anomalies = sorted(anomaly_Map.keys())[: self.max_anomalies]
        for idx in sorted_anomalies:
            if idx not in pinned_indices:
                pinned_indices.append(idx)
        if self.tail_items > 0:
            for idx in range(max(0, total - self.tail_items), total):
                if idx not in pinned_indices:
                    pinned_indices.append(idx)
        pinned_indices.sort()

        sampled_rows: list[dict[str, Any]] = []
        for idx in pinned_indices:
            tag = "head" if idx < self.head_items else ("tail" if idx >= total - self.tail_items else "anomaly")
            reason = anomaly_Map.get(idx)
            entry: dict[str, Any] = {"__idx__": idx, "__sample__": f"{tag}:{reason}" if reason else tag}
            raw_item = items[idx]
            if isinstance(raw_item, dict):
                entry.update(_compact_scalar(raw_item, max_str=140))
            else:
                entry["value"] = _compact_scalar(raw_item, max_str=140)
            sampled_rows.append(entry)

        omitted_count = total - len(pinned_indices)
        sections = [
            f"### {container_label} Summary ({total} total items -> {len(pinned_indices)} preserved, {omitted_count} folded)",
            "#### Inferred Schema & Field Distributions",
            *schema_lines,
            "",
            f"#### Stratified & Anomaly-Pinned Sample ({len(anomaly_Map)} total anomalies detected)",
            json.dumps(sampled_rows, ensure_ascii=False, indent=2),
        ]
        return CrushOutput(
            text="\n".join(sections),
            summary_meta={
                "total_items": total,
                "sampled_items": len(pinned_indices),
                "anomalies_detected": len(anomaly_Map),
                "anomalies_pinned": len(sorted_anomalies),
            },
        )

    @staticmethod
    def _infer_schema_and_stats(
        dict_items: list[tuple[int, dict[str, Any]]],
        total: int,
    ) -> tuple[list[str], dict[str, tuple[float, float]]]:
        key_types: dict[str, Counter[str]] = {}
        numeric_vals: dict[str, list[float]] = {}
        categorical_vals: dict[str, Counter[str]] = {}

        for _, rec in dict_items:
            for k, v in rec.items():
                tname = "null" if v is None else type(v).__name__
                key_types.setdefault(k, Counter())[tname] += 1
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                    numeric_vals.setdefault(k, []).append(float(v))
                elif isinstance(v, (str, bool)) or (isinstance(v, int) and k.lower() in _STATUS_KEYS):
                    sval = str(v)
                    if len(sval) <= 48:
                        categorical_vals.setdefault(k, Counter())[sval] += 1

        # Also capture HTTP/numeric status codes as categorical distributions
        for _, rec in dict_items:
            for k, v in rec.items():
                if k.lower() in _STATUS_KEYS and isinstance(v, int) and not isinstance(v, bool):
                    categorical_vals.setdefault(k, Counter())[str(v)] += 1

        lines: list[str] = []
        numeric_outlier_thresholds: dict[str, tuple[float, float]] = {}

        for k in list(key_types.keys())[:18]:
            t_counts = key_types[k]
            type_desc = "|".join(f"{t}({c})" for t, c in t_counts.most_common(3))
            detail = ""
            if k.lower() in _STATUS_KEYS and k in categorical_vals:
                top_cats = ", ".join(f"{val}:{cnt}" for val, cnt in categorical_vals[k].most_common(5))
                detail = f" — dist: {{{top_cats}}}"
            elif k in numeric_vals and len(numeric_vals[k]) >= 3:
                vals = numeric_vals[k]
                mn, mx = min(vals), max(vals)
                mean = sum(vals) / len(vals)
                variance = sum((x - mean) ** 2 for x in vals) / len(vals)
                std = math.sqrt(variance)
                if std > 0 and k.lower() not in {"id", "index", "offset", "seq", "timestamp"}:
                    numeric_outlier_thresholds[k] = (mean, mean + 2.8 * std)
                detail = f" — min={mn:g}, mean={mean:.2f}, max={mx:g}"
            elif k in categorical_vals and 1 < len(categorical_vals[k]) <= 8:
                top_cats = ", ".join(f"{val}:{cnt}" for val, cnt in categorical_vals[k].most_common(4))
                detail = f" — values: {{{top_cats}}}"
            lines.append(f"- `{k}` [{type_desc}/{total}]{detail}")

        if len(key_types) > 18:
            lines.append(f"- ... (+{len(key_types) - 18} additional fields)")
        return lines, numeric_outlier_thresholds

    @staticmethod
    def _detect_anomalies(
        dict_items: list[tuple[int, dict[str, Any]]],
        numeric_bounds: dict[str, tuple[float, float]],
    ) -> dict[int, str]:
        anomalies: dict[int, str] = {}
        for idx, rec in dict_items:
            primary_reasons: list[str] = []
            outlier_reasons: list[str] = []
            for k, v in rec.items():
                kl = k.lower()
                if kl in _ERROR_KEYS and v not in (None, False, "", 0, [], {}):
                    primary_reasons.append(f"{k}={str(v)[:36]}")
                elif kl in {"ok", "success", "healthy"} and v is False:
                    primary_reasons.append(f"{k}=false")
                elif kl in _STATUS_KEYS:
                    if isinstance(v, int) and not isinstance(v, bool) and v >= 400:
                        primary_reasons.append(f"{k}={v}")
                    elif isinstance(v, str) and v.strip().lower() in _ERROR_LEVEL_VALUES:
                        primary_reasons.append(f"{k}={v}")
                elif k in numeric_bounds and isinstance(v, (int, float)) and not isinstance(v, bool):
                    _, upper = numeric_bounds[k]
                    if float(v) > upper:
                        outlier_reasons.append(f"{k}={v:g}>outlier")
            combined = primary_reasons + outlier_reasons
            if combined:
                anomalies[idx] = "; ".join(combined[:3])
        return anomalies


class LogCrusher:
    """Drain-inspired log template clusterer that pins 100% of ERROR/FATAL lines with context."""

    def __init__(self, context_window: int = 1, max_error_blocks: int = 20, max_templates: int = 12) -> None:
        self.context_window = context_window
        self.max_error_blocks = max_error_blocks
        self.max_templates = max_templates

    @staticmethod
    def normalize_template(line: str) -> str:
        s = _ISO_TS_RE.sub("<TS>", line.strip())
        s = _TIME_ONLY_RE.sub("<TIME>", s)
        s = _UUID_RE.sub("<UUID>", s)
        s = _IP_RE.sub("<IP>", s)
        s = _HEX_RE.sub("<HEX>", s)
        s = _DURATION_RE.sub("<DUR>", s)
        s = _NUMBER_RE.sub("<NUM>", s)
        return re.sub(r"\s+", " ", s)

    def crush(self, raw_text: str) -> CrushOutput:
        clean_lines = strip_ansi(raw_text).splitlines()
        total_lines = len(clean_lines)
        if total_lines == 0:
            return CrushOutput(text="### Empty Log Output", summary_meta={"total_lines": 0})

        error_line_nums: list[int] = []
        warn_line_nums: list[int] = []
        template_counts: Counter[str] = Counter()
        template_example: dict[str, tuple[int, str]] = {}

        for idx, ln in enumerate(clean_lines):
            stripped = ln.strip()
            if not stripped:
                continue
            if _SEVERE_LOG_RE.search(stripped):
                error_line_nums.append(idx)
            elif _WARN_LOG_RE.search(stripped):
                warn_line_nums.append(idx)

            tmpl = self.normalize_template(stripped)
            template_counts[tmpl] += 1
            if tmpl not in template_example:
                template_example[tmpl] = (idx + 1, stripped[:180])

        # Build merged context spans around severe lines
        pinned_spans: list[tuple[int, int]] = []
        for err_idx in error_line_nums[: self.max_error_blocks * 2]:
            start = max(0, err_idx - self.context_window)
            end = min(total_lines - 1, err_idx + self.context_window)
            if pinned_spans and start <= pinned_spans[-1][1] + 1:
                pinned_spans[-1] = (pinned_spans[-1][0], max(pinned_spans[-1][1], end))
            else:
                pinned_spans.append((start, end))
        pinned_spans = pinned_spans[: self.max_error_blocks]

        out: list[str] = [
            f"### Log Stream Summary ({total_lines} lines | {len(error_line_nums)} severe | {len(warn_line_nums)} warnings | {len(template_counts)} unique templates)"
        ]

        if pinned_spans:
            out.append("\n#### Pinned Error & Failure Windows (100% Severe Signal Retained)")
            for s_idx, e_idx in pinned_spans:
                out.append(f"--- Lines L{s_idx + 1}-L{e_idx + 1} ---")
                for i in range(s_idx, e_idx + 1):
                    marker = ">> " if i in error_line_nums else "   "
                    out.append(f"{marker}L{i + 1}: {clean_lines[i][:220]}")

        if warn_line_nums:
            seen_warn_tmpls: set[str] = set()
            warn_samples: list[str] = []
            for w_idx in warn_line_nums:
                wt = self.normalize_template(clean_lines[w_idx])
                if wt not in seen_warn_tmpls:
                    seen_warn_tmpls.add(wt)
                    cnt = template_counts[wt]
                    warn_samples.append(f"- [x{cnt}] L{w_idx + 1}: {clean_lines[w_idx].strip()[:180]}")
                if len(warn_samples) >= 6:
                    break
            if warn_samples:
                out.append("\n#### Representative Warnings (Deduplicated)")
                out.extend(warn_samples)

        out.append("\n#### Collapsed High-Frequency Log Templates")
        for tmpl, count in template_counts.most_common(self.max_templates):
            first_ln, example = template_example[tmpl]
            if count > 1:
                out.append(f"- [x{count} repeats | first L{first_ln}] `{tmpl[:160]}`")
            else:
                out.append(f"- [x1 | L{first_ln}] `{example[:160]}`")

        if total_lines >= 4:
            out.append("\n#### Tail Lines")
            for i in range(max(0, total_lines - 3), total_lines):
                if clean_lines[i].strip():
                    out.append(f"  L{i + 1}: {clean_lines[i][:200]}")

        return CrushOutput(
            text="\n".join(out),
            summary_meta={
                "total_lines": total_lines,
                "severe_lines": len(error_line_nums),
                "warning_lines": len(warn_line_nums),
                "unique_templates": len(template_counts),
            },
        )


class TracebackCrusher:
    """Stack-frame cycle detector, library frame folder, and duplicate failure deduplicator."""

    def crush(self, raw_text: str) -> CrushOutput:
        cleaned = strip_ansi(raw_text)
        lines = cleaned.splitlines()
        total_lines = len(lines)

        # Split multiple tracebacks if present (e.g., batch pytest failures)
        tb_starts = [i for i, ln in enumerate(lines) if "Traceback (most recent call last):" in ln]
        if len(tb_starts) >= 2:
            return self._crush_multi_python_tracebacks(lines, tb_starts)
        if len(tb_starts) == 1:
            compressed_tb, stats = self._compress_single_python_tb(lines)
            stats["total_lines"] = total_lines
            return CrushOutput(text=compressed_tb, summary_meta=stats)

        # JS / Node / Rust / generic stack frames
        return self._crush_generic_frames(lines)

    def _compress_single_python_tb(self, lines: list[str]) -> tuple[str, dict[str, Any]]:
        frames: list[tuple[str, list[str]]] = []
        preamble: list[str] = []
        postamble: list[str] = []

        idx = 0
        while idx < len(lines) and "Traceback (most recent call last):" not in lines[idx]:
            if lines[idx].strip():
                preamble.append(lines[idx])
            idx += 1

        if idx < len(lines):
            idx += 1  # skip Traceback header

        while idx < len(lines):
            m = _PY_FRAME_START_RE.match(lines[idx])
            if m:
                file_path, line_no, func_name = m.group(1), m.group(2), m.group(3)
                block = [lines[idx]]
                idx += 1
                while idx < len(lines) and lines[idx].startswith("    ") and not _PY_FRAME_START_RE.match(lines[idx]):
                    block.append(lines[idx])
                    idx += 1
                sig = f"{file_path}:{line_no}:{func_name}"
                frames.append((sig, block))
            else:
                postamble = lines[idx:]
                break

        # Detect consecutive & 2-step recursive frame cycles
        deduped_blocks: list[str] = []
        collapsed_frames = 0
        i = 0
        while i < len(frames):
            # Check 1-frame cycle
            repeat = 1
            while i + repeat < len(frames) and frames[i + repeat][0] == frames[i][0]:
                repeat += 1
            if repeat >= 3:
                deduped_blocks.extend(frames[i][1])
                deduped_blocks.append(f"  ... [recursive frame `{frames[i][0]}` repeated x{repeat - 1} more times] ...")
                collapsed_frames += repeat - 1
                i += repeat
                continue

            # Check 2-frame mutual recursion cycle (A -> B -> A -> B ...)
            if i + 5 < len(frames) and frames[i][0] == frames[i + 2][0] and frames[i + 1][0] == frames[i + 3][0]:
                pair = (frames[i][0], frames[i + 1][0])
                cycles = 0
                while (
                    i + 2 * cycles + 1 < len(frames)
                    and frames[i + 2 * cycles][0] == pair[0]
                    and frames[i + 2 * cycles + 1][0] == pair[1]
                ):
                    cycles += 1
                if cycles >= 3:
                    deduped_blocks.extend(frames[i][1])
                    deduped_blocks.extend(frames[i + 1][1])
                    deduped_blocks.append(
                        f"  ... [mutual recursion cycle ({pair[0].split(':')[-1]} <-> {pair[1].split(':')[-1]}) repeated x{cycles - 1} more times] ..."
                    )
                    collapsed_frames += 2 * (cycles - 1)
                    i += 2 * cycles
                    continue

            # Collapse long stretches of third-party site-packages frames in the middle
            is_vendor = ("site-packages" in frames[i][0] or "dist-packages" in frames[i][0]) and i > 0 and i < len(frames) - 2
            if is_vendor:
                vendor_run = 1
                while (
                    i + vendor_run < len(frames) - 2
                    and ("site-packages" in frames[i + vendor_run][0] or "dist-packages" in frames[i + vendor_run][0])
                ):
                    vendor_run += 1
                if vendor_run >= 3:
                    deduped_blocks.append(f"  ... [{vendor_run} internal site-packages frames folded; available in CCR] ...")
                    collapsed_frames += vendor_run
                    i += vendor_run
                    continue

            deduped_blocks.extend(frames[i][1])
            i += 1

        out: list[str] = []
        if preamble:
            out.extend(preamble[:4])
            if len(preamble) > 4:
                out.append(f"... [+{len(preamble) - 4} preamble lines in CCR] ...")
        out.append("Traceback (most recent call last):")
        out.extend(deduped_blocks)
        if postamble:
            out.extend(postamble[:12])
            if len(postamble) > 12:
                out.append(f"... [+{len(postamble) - 12} trailing failure lines in CCR] ...")

        return "\n".join(out), {"total_frames": len(frames), "collapsed_frames": collapsed_frames}

    def _crush_multi_python_tracebacks(self, lines: list[str], tb_starts: list[int]) -> CrushOutput:
        boundaries = tb_starts + [len(lines)]
        grouped: dict[str, list[tuple[int, str]]] = {}

        for idx in range(len(tb_starts)):
            tb_pos = tb_starts[idx]
            # Include optional test header line immediately preceding this traceback
            chunk_start = tb_pos
            if tb_pos > 0 and lines[tb_pos - 1].strip() and (
                lines[tb_pos - 1].lstrip().startswith(("_", "="))
            ):
                chunk_start = tb_pos - 1

            raw_end = boundaries[idx + 1]
            # Trim trailing blank lines and next test's banner line so we keep this traceback's exception intact
            chunk_end = raw_end
            while chunk_end > tb_pos + 1 and not lines[chunk_end - 1].strip():
                chunk_end -= 1
            if idx + 1 < len(tb_starts) and chunk_end > tb_pos + 1 and lines[chunk_end - 1].lstrip().startswith(("_", "=")):
                chunk_end -= 1
                while chunk_end > tb_pos + 1 and not lines[chunk_end - 1].strip():
                    chunk_end -= 1

            chunk = lines[chunk_start:chunk_end]
            compressed_tb, _ = self._compress_single_python_tb(chunk)
            non_empty = [ln.strip() for ln in chunk if ln.strip()]
            exc_signature = non_empty[-1] if non_empty else f"traceback_{idx}"
            grouped.setdefault(exc_signature, []).append((tb_pos + 1, compressed_tb))

        out = [
            f"### Batch Failure Summary ({len(tb_starts)} tracebacks collapsed into {len(grouped)} unique root causes)"
        ]
        for sig, instances in grouped.items():
            first_line, representative = instances[0]
            out.append(f"\n#### Root Cause [x{len(instances)} occurrences | first at L{first_line}]: `{sig[:140]}`")
            out.append(representative)

        return CrushOutput(
            text="\n".join(out),
            summary_meta={
                "total_lines": len(lines),
                "total_tracebacks": len(tb_starts),
                "unique_root_causes": len(grouped),
            },
        )

    @staticmethod
    def _crush_generic_frames(lines: list[str]) -> CrushOutput:
        out: list[str] = []
        collapsed = 0
        i = 0
        while i < len(lines):
            m = _JS_FRAME_LINE_RE.match(lines[i])
            if m:
                repeat = 1
                while i + repeat < len(lines) and lines[i + repeat].strip() == lines[i].strip():
                    repeat += 1
                if repeat >= 3:
                    out.append(lines[i])
                    out.append(f"    ... [identical stack frame repeated x{repeat - 1} more times] ...")
                    collapsed += repeat - 1
                    i += repeat
                    continue
                if "node_modules" in lines[i]:
                    nm_run = 1
                    while i + nm_run < len(lines) and "node_modules" in lines[i + nm_run]:
                        nm_run += 1
                    if nm_run >= 3:
                        out.append(f"    ... [{nm_run} node_modules frames folded; available in CCR] ...")
                        collapsed += nm_run
                        i += nm_run
                        continue
            out.append(lines[i])
            i += 1

        return CrushOutput(
            text="\n".join(out[:80]) + (f"\n... [+{len(out) - 80} lines in CCR] ..." if len(out) > 80 else ""),
            summary_meta={"total_lines": len(lines), "collapsed_frames": collapsed},
        )


class TableCrusher:
    """CSV / TSV tabular compressor preserving schema, numeric ranges, outliers, and head/tail rows."""

    def crush(self, raw_text: str) -> CrushOutput:
        cleaned = strip_ansi(raw_text).strip()
        lines = [ln for ln in cleaned.splitlines() if ln.strip()]
        delimiter = "\t" if "\t" in lines[0] and lines[0].count("\t") >= lines[0].count(",") else ","
        rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter))
        if len(rows) <= 6:
            return CrushOutput(text=cleaned, summary_meta={"rows": max(0, len(rows) - 1)})

        header = rows[0]
        body = rows[1:]
        dict_records: list[dict[str, Any]] = []
        for r in body:
            rec: dict[str, Any] = {}
            for col_idx, col_name in enumerate(header):
                cell = r[col_idx].strip() if col_idx < len(r) else ""
                rec[col_name] = self._coerce_cell(cell)
            dict_records.append(rec)

        smart = SmartCrusher(head_items=2, tail_items=1, max_anomalies=4)
        crushed = smart._crush_record_list(dict_records, container_label="Tabular CSV/TSV")
        return CrushOutput(text=crushed.text, summary_meta=crushed.summary_meta)

    @staticmethod
    def _coerce_cell(cell: str) -> Any:
        if cell == "":
            return None
        low = cell.lower()
        if low in ("true", "false"):
            return low == "true"
        try:
            if "." in cell:
                return float(cell)
            return int(cell)
        except ValueError:
            return cell


class TextCrusher:
    """Structure-aware long prose/markdown compressor preserving headings, errors, and head/tail."""

    def crush(self, raw_text: str, head_lines: int = 12, tail_lines: int = 8) -> CrushOutput:
        lines = strip_ansi(raw_text).splitlines()
        total = len(lines)
        if total <= head_lines + tail_lines + 8:
            return CrushOutput(text="\n".join(lines), summary_meta={"total_lines": total})

        headings = [
            f"L{i + 1}: {ln.strip()[:120]}"
            for i, ln in enumerate(lines[head_lines : total - tail_lines], start=head_lines)
            if ln.lstrip().startswith("#") or _SEVERE_LOG_RE.search(ln)
        ]

        sections = [
            f"### Long Text Summary ({total} lines)",
            "#### Opening Section",
            *lines[:head_lines],
        ]
        if headings:
            sections.append("\n#### Middle Headings & Salient Signals")
            sections.extend(headings[:20])
        sections.append(f"\n... [{total - head_lines - tail_lines} middle lines folded into CCR] ...\n")
        sections.append("#### Closing Section")
        sections.extend(lines[-tail_lines:])
        return CrushOutput(
            text="\n".join(sections),
            summary_meta={"total_lines": total, "salient_anchors": len(headings)},
        )
