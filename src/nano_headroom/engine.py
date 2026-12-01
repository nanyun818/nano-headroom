"""HeadroomEngine: End-to-end Compress-Cache-Retrieve (CCR) orchestrator, CLI wrapper, and benchmark suite."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .aligner import AlignedPrompt, CacheAligner
from .crushers import CrushOutput, LogCrusher, SmartCrusher, TableCrusher, TextCrusher, TracebackCrusher
from .router import ContentRouter, Modality
from .store import CCRStore
from .tokens import compute_savings_pct, estimate_tokens, format_token_delta


def default_vault_path() -> Path:
    """Resolve local CCR vault path (honoring NANO_HEADROOM_VAULT or workspace .headroom/vault.sqlite3)."""
    env_override = os.environ.get("NANO_HEADROOM_VAULT", "").strip()
    if env_override:
        return Path(env_override).expanduser().resolve()
    return (Path.cwd() / ".headroom" / "vault.sqlite3").resolve()


@dataclass
class CompressedResult:
    """Structured result returned after CCR compression."""

    uri: str
    hash_id: str
    modality: str
    bypassed: bool
    raw_tokens: int
    compressed_tokens: int
    savings_pct: float
    compressed_text: str
    metadata: dict[str, Any] = field(default_factory=dict)


class HeadroomEngine:
    """Unified reversible context compression engine combining ContentRouter, Crushers, and CCRStore."""

    def __init__(
        self,
        store: CCRStore | None = None,
        *,
        min_tokens_to_compress: int = 90,
    ) -> None:
        self.store = store if store is not None else CCRStore(":memory:")
        self.min_tokens_to_compress = min_tokens_to_compress
        self.router = ContentRouter()
        self.smart_crusher = SmartCrusher()
        self.log_crusher = LogCrusher()
        self.tb_crusher = TracebackCrusher()
        self.table_crusher = TableCrusher()
        self.text_crusher = TextCrusher()
        self.aligner = CacheAligner()

    def compress(
        self,
        payload: str,
        *,
        source: str = "inline",
        modality_hint: str | None = None,
        force: bool = False,
    ) -> CompressedResult:
        raw_tokens = estimate_tokens(payload)
        modality = self.router.detect(payload, hint=modality_hint)

        if not force and raw_tokens < self.min_tokens_to_compress:
            return CompressedResult(
                uri="",
                hash_id="",
                modality=modality.value,
                bypassed=True,
                raw_tokens=raw_tokens,
                compressed_tokens=raw_tokens,
                savings_pct=0.0,
                compressed_text=payload,
                metadata={"reason": "below_min_token_threshold"},
            )

        crush_out = self._dispatch_crush(payload, modality)
        provisional_tokens = estimate_tokens(crush_out.text) + 32

        # Never inflate payloads when force=False and compression yields no gain
        if not force and provisional_tokens >= raw_tokens:
            return CompressedResult(
                uri="",
                hash_id="",
                modality=modality.value,
                bypassed=True,
                raw_tokens=raw_tokens,
                compressed_tokens=raw_tokens,
                savings_pct=0.0,
                compressed_text=payload,
                metadata={"reason": "already_compact"},
            )

        # Store raw payload in CCR vault first to obtain deterministic short hash
        hash_id = self.store.put(
            raw_text=payload,
            compressed_text=crush_out.text,
            modality=modality.value,
            raw_tokens=raw_tokens,
            compressed_tokens=provisional_tokens,
            source=source,
            metadata=crush_out.summary_meta,
        )
        uri = f"ccr://{hash_id}"
        footer = self._build_ccr_footer(uri, hash_id, modality, raw_tokens, crush_out.text)
        final_text = f"{crush_out.text}\n\n{footer}"
        final_tokens = estimate_tokens(final_text)

        # Update accurate final token count including CCR footer
        self.store.put(
            raw_text=payload,
            compressed_text=final_text,
            modality=modality.value,
            raw_tokens=raw_tokens,
            compressed_tokens=final_tokens,
            source=source,
            metadata=crush_out.summary_meta,
        )

        return CompressedResult(
            uri=uri,
            hash_id=hash_id,
            modality=modality.value,
            bypassed=False,
            raw_tokens=raw_tokens,
            compressed_tokens=final_tokens,
            savings_pct=compute_savings_pct(raw_tokens, final_tokens),
            compressed_text=final_text,
            metadata=crush_out.summary_meta,
        )

    def _dispatch_crush(self, payload: str, modality: Modality) -> CrushOutput:
        try:
            if modality == Modality.JSON:
                return self.smart_crusher.crush_json(payload)
            if modality == Modality.JSONL:
                return self.smart_crusher.crush_jsonl(payload)
            if modality == Modality.TRACEBACK:
                return self.tb_crusher.crush(payload)
            if modality == Modality.LOG:
                return self.log_crusher.crush(payload)
            if modality == Modality.CSV:
                return self.table_crusher.crush(payload)
        except Exception:
            # Resilient fallback to text crusher if malformed payload slips past router
            pass
        return self.text_crusher.crush(payload)

    @staticmethod
    def _build_ccr_footer(uri: str, hash_id: str, modality: Modality, raw_tokens: int, body: str) -> str:
        est_comp = estimate_tokens(body) + 34
        delta = format_token_delta(raw_tokens, est_comp)
        if modality in (Modality.JSON, Modality.JSONL, Modality.CSV):
            hint = f"retrieve --slice 0:20 {hash_id} | grep {hash_id} <pattern>"
        else:
            hint = f"retrieve --lines 1:80 {hash_id} | grep {hash_id} <pattern>"
        return f"[CCR Vault {uri} | modality={modality.value} | {delta} | lossless on-demand: `nano-headroom {hint}`]"

    def retrieve(self, ref: str, **kwargs: Any) -> dict[str, Any]:
        return self.store.retrieve(ref, **kwargs)

    def grep(self, ref: str, pattern: str, **kwargs: Any) -> dict[str, Any]:
        return self.store.grep(ref, pattern, **kwargs)

    def align_prompt(self, prompt: str) -> AlignedPrompt:
        return self.aligner.align(prompt)

    def exec_command(
        self,
        command: list[str] | str,
        *,
        cwd: str | Path | None = None,
        timeout: int = 60,
    ) -> dict[str, Any]:
        """Execute a command, capture stdout/stderr, and auto-compress bloated output via CCR."""
        use_shell = isinstance(command, str)
        cmd_label = command if isinstance(command, str) else " ".join(command)
        proc = subprocess.run(
            command,
            shell=use_shell,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        combined = proc.stdout or ""
        if proc.stderr:
            combined = f"{combined}\n{proc.stderr}" if combined else proc.stderr
        result = self.compress(combined, source=f"exec:{cmd_label[:80]}")
        return {
            "command": cmd_label,
            "exit_code": proc.returncode,
            "uri": result.uri,
            "modality": result.modality,
            "raw_tokens": result.raw_tokens,
            "compressed_tokens": result.compressed_tokens,
            "savings_pct": result.savings_pct,
            "output": result.compressed_text,
        }


def build_synthetic_workloads() -> list[tuple[str, str, str]]:
    """Generate 4 realistic, deterministic agent workloads with planted needles for benchmarking."""
    # 1. 400-record API JSON response with 3 hidden error/latency outliers
    api_items: list[dict[str, Any]] = []
    for i in range(400):
        rec: dict[str, Any] = {
            "id": f"pod-{i:04d}",
            "service": "checkout-worker" if i % 2 == 0 else "inventory-sync",
            "region": "us-east-1" if i % 3 else "eu-central-1",
            "status": 200,
            "latency_ms": 18 + (i % 9),
            "error": None,
        }
        if i == 137:
            rec["status"] = 502
            rec["latency_ms"] = 4820
            rec["error"] = "UpstreamGatewayTimeout: payment-ledger-v2 timed out after 4800ms"
        elif i == 289:
            rec["status"] = 500
            rec["latency_ms"] = 910
            rec["error"] = "DeadlockDetected: lock wait timeout exceeded on table orders"
        elif i == 341:
            rec["latency_ms"] = 3950
            rec["status"] = 429
            rec["error"] = "RateLimitExceeded: tenant quota exhausted"
        api_items.append(rec)
    json_payload = json.dumps(
        {"meta": {"cluster": "prod-alpha", "total": 400, "page": 1}, "items": api_items},
        indent=2,
    )

    # 2. 900-line microservice runtime log with 2 buried severe error events
    log_lines: list[str] = []
    for i in range(900):
        sec = i % 60
        minute = (i // 60) % 60
        ts = f"2026-12-01T14:{minute:02d}:{sec:02d}.120Z"
        if i == 412:
            log_lines.append(
                f"{ts} ERROR [shard-03] ConnectionResetError: Redis sentinel 10.24.8.19:6379 dropped replica sync"
            )
        elif i == 733:
            log_lines.append(
                f"{ts} FATAL [worker-07] OutOfMemoryError: tensor arena allocation 8192MB failed in batch_step=733"
            )
        elif i % 95 == 0:
            log_lines.append(f"{ts} WARN  [pool-mgr] Connection pool utilization above 82% (active=41/50)")
        else:
            req_uuid = f"00000000-1111-2222-3333-{i:012d}"
            log_lines.append(
                f"{ts} INFO  [http-ingress] GET /v1/healthz trace={req_uuid} ip=10.0.4.{i % 250} status=200 dur={4 + (i % 7)}ms"
            )
    log_payload = "\n".join(log_lines)

    # 3. Multi-test pytest failure output with deep mutual recursion & duplicate root causes
    single_tb_lines = [
        "Traceback (most recent call last):",
        '  File "app/api/router.py", line 42, in dispatch_request',
        "    return handler(ctx)",
    ]
    for _ in range(6):
        single_tb_lines.extend(
            [
                '  File "/env/lib/python3.11/site-packages/starlette/middleware.py", line 88, in __call__',
                "    return await self.app(scope, receive, send)",
            ]
        )
    for _ in range(28):
        single_tb_lines.extend(
            [
                '  File "app/graph/resolver.py", line 114, in expand_node',
                "    return evaluate_edges(node.children)",
                '  File "app/graph/resolver.py", line 129, in evaluate_edges',
                "    return [expand_node(child) for child in edges]",
            ]
        )
    single_tb_lines.append("RecursionError: maximum cyclic graph depth exceeded on node 'auth-policy'")
    tb_payload = "\n\n".join([f"___ test_graph_case_{k} ___\n" + "\n".join(single_tb_lines) for k in range(6)])

    # 4. 300-row CSV batch benchmark metrics with 2 outlier regressions
    csv_lines = ["step,endpoint,status,p99_ms,throughput_rps,notes"]
    for i in range(300):
        if i == 184:
            csv_lines.append(f"{i},/v2/embeddings,503,6420.5,12.4,GPU_OOM_SPIKE")
        elif i == 251:
            csv_lines.append(f"{i},/v2/rerank,500,5110.0,19.1,CUDA_STREAM_STALL")
        else:
            csv_lines.append(f"{i},/v2/chat,200,{42.0 + (i % 11):.1f},{840 + (i % 35)},nominal")
    csv_payload = "\n".join(csv_lines)

    return [
        ("Cloud API JSON (400 pods, 3 anomalies)", json_payload, "DeadlockDetected"),
        ("K8s Service Logs (900 lines, 2 errors)", log_payload, "OutOfMemoryError"),
        ("Pytest Recursive Tracebacks (6x cycles)", tb_payload, "RecursionError"),
        ("Telemetry CSV (300 rows, 2 spikes)", csv_payload, "GPU_OOM_SPIKE"),
    ]


def run_benchmark() -> dict[str, Any]:
    """Run deterministic CCR compression + anomaly retention + SHA-256 round-trip benchmark."""
    store = CCRStore(":memory:")
    engine = HeadroomEngine(store=store)
    rows: list[dict[str, Any]] = []

    total_raw = 0
    total_comp = 0
    for label, payload, needle in build_synthetic_workloads():
        res = engine.compress(payload, source=label, force=True)
        restored = engine.retrieve(res.hash_id)
        sha_raw = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        sha_restored = hashlib.sha256(restored["content"].encode("utf-8")).hexdigest()
        needle_preserved = needle in res.compressed_text
        lossless_ok = sha_raw == sha_restored

        total_raw += res.raw_tokens
        total_comp += res.compressed_tokens
        rows.append(
            {
                "workload": label,
                "modality": res.modality,
                "raw_tokens": res.raw_tokens,
                "compressed_tokens": res.compressed_tokens,
                "savings_pct": res.savings_pct,
                "needle_preserved": needle_preserved,
                "lossless_sha256": lossless_ok,
                "uri": res.uri,
            }
        )

    overall_pct = compute_savings_pct(total_raw, total_comp)
    store.close()
    return {
        "rows": rows,
        "total_raw_tokens": total_raw,
        "total_compressed_tokens": total_comp,
        "tokens_saved": total_raw - total_comp,
        "overall_savings_pct": overall_pct,
        "all_needles_preserved": all(r["needle_preserved"] for r in rows),
        "all_lossless_verified": all(r["lossless_sha256"] for r in rows),
    }
